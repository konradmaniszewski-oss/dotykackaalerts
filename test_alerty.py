import tempfile
import unittest
import urllib.error
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone
from alerty import Store, Engine, Config, now, stamp, Dotypos, TZ, canceled, structural

class BotTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.s=Store(Path(self.tmp.name))
        self.c=Config()
        self.e=Engine(self.c,self.s,None,None)
        self.t=stamp(now())
    def tearDown(self):
        self.s.db.close()
        self.tmp.cleanup()
    def order(self, **kw):
        return dict(id=1,documentType="RECEIPT",versionDate=self.t,created=self.t,paid=False,flags=0,**kw)
    def item(self, **kw):
        r=dict(id=2,_orderId=1,versionDate=self.t,created=self.t,quantity=2,unitPriceWithVat=20,billedUnitPriceWithVat=20,totalPriceWithVat=40)
        r.update(kw)
        return r
    def log(self, typ, amount, **kw):
        return dict(id=3,transactionType=typ,amount=amount,created=self.t,versionDate=self.t,**kw)
    def kinds(self):
        return [r["kind"] for r in self.s.db.execute("SELECT kind FROM events")]
    def apply(self, **batches):
        with self.s.db:
            self.e.apply(batches)
    def test_discount_threshold(self):
        self.apply(**{"order-items":[self.item(discountPercent=5)]})
        self.assertNotIn("discount",self.kinds())
        self.apply(**{"order-items":[self.item(discountPercent=6,billedUnitPriceWithVat=18.8)]})
        self.assertIn("discount",self.kinds())
    def test_refund_not_payout(self):
        self.apply(**{"money-logs":[self.log("REFUND",-150)]})
        self.assertEqual(self.kinds(),["refund"])
    def test_register_not_payout(self):
        self.apply(**{"money-logs":[self.log("REGISTER_CLOSE",-500)]})
        self.assertEqual(self.kinds(),[])
    def test_no_description_payout(self):
        self.apply(**{"money-logs":[self.log("CASH_IN_OUT",-5)]})
        self.assertEqual(self.kinds(),["cash_out"])
    def apply_split(self, source_order_id=1, **replacement_fields):
        self.split_at = now()
        source = self.item(_productId=10)
        self.apply(orders=[self.order()], **{"order-items": [source]})
        replacement_order = {**self.order(), "id": 3, "_sourceOrderId": source_order_id}
        replacement = self.item(id=4, _orderId=3, _relatedOrderItemId=2, _productId=10)
        replacement.update(replacement_fields)
        removed = self.item(_productId=10, canceledDate=self.t, quantity=0, totalPriceWithVat=0)
        self.apply(orders=[replacement_order], **{"order-items": [removed, replacement]})
        return replacement

    def test_split_with_linked_replacement(self):
        self.apply_split()
        self.settle_split()
        self.assertEqual(self.kinds(), [])

    def test_unlinked_similar_item_does_not_hide_void(self):
        self.apply_split(_relatedOrderItemId=None)
        self.settle_split()
        self.assertEqual(self.kinds(), ["item_void"])

    def test_missing_order_link_does_not_hide_void(self):
        self.apply_split(source_order_id=None)
        self.settle_split()
        self.assertEqual(self.kinds(), ["item_void"])

    def test_inactive_replacement_does_not_hide_void(self):
        self.apply_split(canceledDate=self.t)
        self.settle_split()
        voids = [row["k"] for row in self.s.db.execute("SELECT k FROM events WHERE kind='item_void'")]
        self.assertTrue(any(key.startswith("item_void:2:") for key in voids))

    def test_mismatched_quantity_does_not_hide_void(self):
        self.apply_split(quantity=1)
        self.settle_split()
        self.assertEqual(self.kinds(), ["item_void"])

    def test_void_after_split_on_destination(self):
        from unittest.mock import patch
        replacement = self.apply_split()
        self.settle_split()
        self.split_at += self.c.overlap + timedelta(seconds=2)
        with patch("alerty.now", return_value=self.split_at):
            self.apply(**{"order-items": [{**replacement, "canceledDate": stamp(self.split_at),
                                           "versionDate": stamp(self.split_at),
                                           "quantity": 0, "totalPriceWithVat": 0}]})
        self.settle_split()
        self.assertEqual(self.kinds(), ["item_void"])

    def test_structural_source_without_links(self):
        for bit in (4, 17):  # MERGED and MOVED_FROM
            with self.subTest(bit=bit):
                self.apply(orders=[self.order()], **{"order-items": [self.item()]})
                source = {**self.order(), "flags": 1 << bit, "canceledDate": self.t}
                self.apply(orders=[source], **{"order-items": [self.item(canceledDate=self.t)]})
                self.assertEqual(self.kinds(), [])

    def test_partial_cancellation_and_move_destination_can_have_real_void(self):
        for bit, item_id in ((0, 2), (18, 5)):  # CANCELED_PART and MOVED_TO
            with self.subTest(bit=bit):
                self.apply(orders=[{**self.order(), "flags": 1 << bit}],
                           **{"order-items": [self.item(id=item_id)]})
                self.apply(**{"order-items": [self.item(id=item_id, canceledDate=self.t)]})
        self.assertEqual(self.kinds(), ["item_void", "item_void"])

    def test_cancel_group(self):
        self.apply(orders=[self.order()],**{"order-items":[self.item()]})
        o=self.order()
        o["flags"]=2
        o["canceledDate"]=self.t
        self.apply(orders=[o],**{"order-items":[self.item(canceledDate=self.t,quantity=0)]})
        self.assertEqual(self.kinds(),["order_cancel"])
    def test_explicit_cancellation_with_structural_flags_is_reported(self):
        self.apply(orders=[self.order()])
        self.apply(orders=[{**self.order(), "flags": (1 << 1) | (1 << 18),
                            "canceledDate": self.t}])
        self.assertEqual(self.kinds(), ["order_cancel"])

    def test_quantity(self):
        self.apply(**{"order-items":[self.item()]})
        self.apply(**{"order-items":[self.item(quantity=1,totalPriceWithVat=20)]})
        self.assertEqual(self.kinds(),["quantity_down"])
    def test_dedup(self):
        r=self.log("REFUND",-20)
        self.apply(**{"money-logs":[r]})
        self.apply(**{"money-logs":[r]})
        self.assertEqual(self.kinds(),["refund"])
    def split_fixture(self, products=(10,), quantity=2):
        self.split_at = now()
        self.split_time = stamp(self.split_at)
        self.created = stamp(self.split_at - timedelta(hours=1))
        self.source_order = {**self.order(), "created": self.created,
                             "documentNumber": "0", "_tableId": 20, "_branchId": 1}
        self.target_order = {**self.source_order, "id": 3, "paid": True}
        self.source_items = [
            self.item(id=100 + i, _productId=product, _employeeId=9, created=self.created,
                      quantity=quantity, totalPriceWithVat=20 * quantity,
                      versionDate=self.created)
            for i, product in enumerate(products)
        ]
        self.apply(orders=[self.source_order], **{"order-items": self.source_items})

    def split_changes(self, remaining=0, moved=2, **target_fields):
        source = [{**item, "versionDate": self.split_time,
                   "quantity": remaining, "totalPriceWithVat": remaining * 20,
                   **({"canceledDate": self.split_time} if not remaining else {})}
                  for item in self.source_items]
        targets = [{**item, "id": item["id"] + 100, "_orderId": 3,
                    "versionDate": self.split_time, "quantity": moved,
                    "totalPriceWithVat": moved * 20, **target_fields}
                   for item in self.source_items]
        return source, targets

    def settle_split(self):
        from unittest.mock import patch
        at = self.split_at + self.c.overlap + timedelta(seconds=1)
        with patch("alerty.now", return_value=at), self.s.db:
            self.e.apply({})
            self.e.aggregate(at)

    def test_unlinked_paid_split_is_not_late_void_or_series(self):
        self.split_fixture(products=range(10, 16))
        removed, targets = self.split_changes()
        self.apply(orders=[self.target_order], **{"order-items": targets + removed})
        self.settle_split()
        self.assertEqual(self.kinds(), [])

    def test_split_partial_quantity_across_cycles_and_restart(self):
        self.split_fixture()
        reduced, targets = self.split_changes(remaining=1, moved=1)
        self.apply(**{"order-items": reduced})
        self.assertEqual(self.kinds(), [])
        self.s.db.close()
        self.s = Store(Path(self.tmp.name))
        self.e = Engine(self.c, self.s, None, None)
        self.apply(**{"order-items": targets})
        self.apply(orders=[self.target_order])
        self.settle_split()
        self.assertEqual(self.kinds(), [])

    def test_split_target_seen_first_and_multiple_receipts(self):
        self.split_fixture(quantity=3)
        removed, targets = self.split_changes(moved=1)
        second_order = {**self.target_order, "id": 4}
        second_item = {**targets[0], "id": 300, "_orderId": 4, "quantity": 2,
                       "totalPriceWithVat": 40}
        self.apply(orders=[self.target_order, second_order],
                   **{"order-items": [*targets, second_item]})
        self.apply(**{"order-items": removed})
        self.settle_split()
        self.assertEqual(self.kinds(), [])

    def test_ambiguous_replacement_keeps_void_and_real_order_number(self):
        self.split_fixture()
        removed, targets = self.split_changes()
        second_order = {**self.target_order, "id": 4}
        self.apply(orders=[self.target_order, second_order], **{
            "order-items": [*removed, *targets, {**targets[0], "id": 300, "_orderId": 4}]})
        self.settle_split()
        self.assertEqual(self.kinds(), ["item_void"])
        message = self.s.db.execute("SELECT message FROM events").fetchone()[0]
        self.assertIn("PÓŹNE STORNO", message)
        self.assertIn("Rachunek: 1", message)

    def test_unmatched_reduction_with_related_id_still_alerts(self):
        self.split_fixture()
        reduced, _ = self.split_changes(remaining=1)
        reduced[0]["_relatedOrderItemId"] = 99
        self.apply(**{"order-items": reduced})
        self.settle_split()
        self.assertEqual(self.kinds(), ["quantity_down"])

    def test_candidate_cannot_cover_two_source_items(self):
        self.split_fixture(products=(10, 10))
        removed, targets = self.split_changes()
        self.apply(orders=[self.target_order], **{"order-items": [*removed, targets[0]]})
        self.settle_split()
        self.assertEqual(self.kinds(), ["item_void", "item_void"])

    def test_other_table_does_not_hide_void(self):
        self.split_fixture()
        removed, targets = self.split_changes()
        self.apply(orders=[{**self.target_order, "_tableId": 21}],
                   **{"order-items": [*removed, *targets]})
        self.settle_split()
        self.assertEqual(self.kinds(), ["item_void"])

    def test_conflicting_explicit_link_does_not_hide_void(self):
        self.split_fixture()
        removed, targets = self.split_changes(_relatedOrderItemId=999)
        self.apply(orders=[self.target_order], **{"order-items": [*removed, *targets]})
        self.settle_split()
        self.assertEqual(self.kinds(), ["item_void"])

    def test_reduction_without_full_quantity_balance_still_alerts(self):
        self.split_fixture(quantity=3)
        reduced, targets = self.split_changes(remaining=1, moved=1)
        self.apply(orders=[self.target_order], **{"order-items": [*reduced, *targets]})
        self.settle_split()
        self.assertEqual(self.kinds(), ["quantity_down"])

    def test_unmatched_voids_still_count_once_toward_series(self):
        self.split_fixture(products=range(10, 16))
        removed, _ = self.split_changes()
        self.apply(**{"order-items": removed})
        self.apply(**{"order-items": removed})
        self.settle_split()
        self.settle_split()
        self.assertEqual(self.kinds().count("item_void"), 6)
        self.assertEqual(self.kinds().count("aggregate"), 1)

    def test_source_order_id_can_be_recovered_from_previous_item(self):
        self.split_fixture()
        removed, targets = self.split_changes()
        removed[0]["_orderId"] = 0
        self.apply(orders=[self.target_order], **{"order-items": [*removed, *targets]})
        self.settle_split()
        self.assertEqual(self.kinds(), [])

    def test_replacement_after_deadline_does_not_silence_void(self):
        from unittest.mock import patch
        self.split_fixture()
        removed, targets = self.split_changes()
        self.apply(**{"order-items": removed})
        with patch("alerty.now", return_value=self.split_at + self.c.overlap + timedelta(seconds=1)):
            self.apply(orders=[self.target_order], **{"order-items": targets})
        self.assertEqual(self.kinds(), ["item_void"])

    def test_outbox_retry(self):
        self.apply(**{"money-logs":[self.log("REFUND",-20)]})
        def no(s): raise RuntimeError()
        with self.assertRaises(RuntimeError):
            self.s.outbox(SimpleNamespace(send=no))
        self.assertEqual(self.s.db.execute("SELECT sent FROM events").fetchone()[0],0)
        msgs=[]
        self.s.outbox(SimpleNamespace(send=msgs.append))
        self.assertEqual(len(msgs),1)
        self.assertEqual(self.s.db.execute("SELECT sent FROM events").fetchone()[0],1)
    def test_paging(self):
        api=Dotypos(self.c)
        api.get=lambda ep,params,missing: {"data":[{}]*100} if params["page"]<=21 else {"data":[{}]}
        self.assertEqual(len(list(api.pages("orders"))),2101)
    def test_failed_sync_cursor(self):
        class API:
            def changes(self, ep, start):
                if ep=="money-logs": raise RuntimeError()
                return []
        self.e.api=API()
        with self.assertRaises(RuntimeError): self.e.sync()
        self.assertIsNone(self.s.meta("checkpoint"))
    def test_report(self):
        self.apply(**{"money-logs":[self.log("SALE",100,paymentTypeId=900000001)]})
        report=self.e.report(now().astimezone(TZ).date())
        self.assertIn("Gotówka: 100.00",report)
    def sync_report(self, open_orders, **changes):
        def read_open():
            if isinstance(open_orders, Exception):
                raise open_orders
            return open_orders

        self.e.api = SimpleNamespace(
            changes=lambda ep, start: changes.get(ep, []),
            pages=lambda ep: [],
            open_orders=read_open,
        )
        self.e.sync()
        return self.e.report(now().astimezone(TZ).date())

    def test_report_open_order_partial_then_closed(self):
        at = datetime(2026, 12, 31, 12, tzinfo=timezone.utc)
        self.t = stamp(at)
        order = self.order(totalValueRounded=100, currency="PLN", _branchId=5)
        part = self.log("SALE", 30, _orderId=1, _branchId=5, currency="PLN")
        with patch("alerty.now", return_value=at):
            report = self.sync_report([order])
            self.assertIn("Płatności netto wg logów: 0.00 zł", report)
            self.assertIn("Otwarte rachunki: 100.00 zł", report)
            self.assertIn("Razem z otwartymi: 100.00 zł", report)
            partial = {**order, "flags": 1 << 6}
            report = self.sync_report([partial], **{"money-logs": [part]})
            self.assertIn("Płatności netto wg logów: 30.00 zł", report)
            self.assertIn("Otwarte rachunki: 70.00 zł", report)
            self.assertIn("Razem z otwartymi: 100.00 zł", report)
        with patch("alerty.now", return_value=at + timedelta(seconds=60)):
            finished = {**order, "paid": True, "completed": stamp(now()), "versionDate": stamp(now())}
            final = {**part, "id": 4, "amount": 70}
            # The order update can arrive before the last payment log.
            report = self.sync_report([partial], orders=[finished])
            self.assertIn("Otwarte rachunki: 0.00 zł", report)
            report = self.sync_report([], **{"money-logs": [final]})
            self.assertIn("Płatności netto wg logów: 100.00 zł", report)
            self.assertIn("Otwarte rachunki: 0.00 zł", report)
            self.assertIn("Razem z otwartymi: 100.00 zł", report)

    def test_report_open_orders_full_snapshot_includes_yesterday_and_excludes_voids(self):
        at = datetime(2026, 12, 31, 12, tzinfo=timezone.utc)
        self.t = stamp(at)
        yesterday = self.order(totalValueRounded=45)
        yesterday["created"] = stamp(at - timedelta(days=1))
        canceled = {**yesterday, "id": 2, "canceledDate": self.t}
        merged = {**yesterday, "id": 3, "flags": 1 << 4}
        partial_void = {**yesterday, "id": 4, "flags": 1, "totalValueRounded": 15}
        with patch("alerty.now", return_value=at):
            report = self.sync_report([yesterday, canceled, merged, partial_void])
            self.assertIn("Otwarte rachunki: 60.00 zł", report)
            historical = self.e.report(at.astimezone(TZ).date() - timedelta(days=1))
            self.assertNotIn("Otwarte rachunki", historical)
            self.assertNotIn("Razem z otwartymi", historical)
            self.assertNotIn("Otwarte rachunki", self.e.report(at.astimezone(TZ).date(), "kasa"))

    def test_report_empty_snapshot_is_distinct_from_failed_or_stale_snapshot(self):
        at = datetime(2026, 12, 31, 12, tzinfo=timezone.utc)
        self.t = stamp(at)
        day = at.astimezone(TZ).date()
        with patch("alerty.now", return_value=at):
            self.assertIn("Otwarte rachunki: dane niedostępne", self.e.report(day))
            report = self.sync_report([])
            self.assertIn("Otwarte rachunki: 0.00 zł", report)
            self.assertIn("Razem z otwartymi: 0.00 zł", report)
            with patch("alerty.now", return_value=at + timedelta(hours=2)):
                self.assertIn("Otwarte rachunki: dane niedostępne", self.e.report(day))
            log = self.log("SALE", 21, _orderId=1)
            report = self.sync_report(OSError(), **{"money-logs": [log]})
            self.assertIn("Płatności netto wg logów: 21.00 zł", report)
            self.assertIn("Otwarte rachunki: dane niedostępne", report)
            self.assertIn("Razem z otwartymi: dane niedostępne", report)

    def test_report_open_order_requires_reconcilable_partial_payment(self):
        at = datetime(2026, 12, 31, 12, tzinfo=timezone.utc)
        self.t = stamp(at)
        order = {**self.order(totalValueRounded=100, _branchId=5), "flags": 1 << 6}
        with patch("alerty.now", return_value=at):
            self.assertIn("Otwarte rachunki: dane niedostępne", self.sync_report([order]))
            payment = self.log("SALE", 30, _orderId=1, _branchId=6)
            report = self.sync_report([order], **{"money-logs": [payment]})
            self.assertIn("Otwarte rachunki: dane niedostępne", report)
            refund = self.log("REFUND", 5, _orderId=1, _branchId=5)
            payment.update(id=4, _branchId=5)
            report = self.sync_report([order], **{"money-logs": [payment, refund]})
            self.assertIn("Płatności netto wg logów: 25.00 zł", report)
            self.assertIn("Otwarte rachunki: 75.00 zł", report)
            self.assertIn("Razem z otwartymi: 100.00 zł", report)

    def test_report_does_not_add_different_currencies(self):
        at = datetime(2026, 12, 31, 12, tzinfo=timezone.utc)
        self.t = stamp(at)
        order = self.order(totalValueRounded=100, currency="PLN")
        payment = self.log("SALE", 30, _orderId=9, currency="EUR")
        with patch("alerty.now", return_value=at):
            report = self.sync_report([order], **{"money-logs": [payment]})
            self.assertIn("Otwarte rachunki: 100.00 zł", report)
            self.assertIn("Razem z otwartymi: dane niedostępne", report)

    def test_open_orders_rejects_null_response(self):
        api = Dotypos(self.c)
        api.get = lambda *args, **kwargs: None
        with self.assertRaises(ValueError):
            api.open_orders()

    def test_open_orders_uses_named_filter_and_does_not_ignore_404(self):
        api = Dotypos(self.c)
        calls = []

        def get(endpoint, params, missing):
            calls.append((endpoint, params, missing))
            if params["page"] == 2:
                raise urllib.error.HTTPError("", 404, "Not Found", None, None)
            return {"data": [{}] * 100}

        api.get = get
        with self.assertRaises(urllib.error.HTTPError):
            api.open_orders()
        self.assertEqual(calls, [
            ("orders", {"namedFilter": "openOrders", "page": 1, "limit": 100}, False),
            ("orders", {"namedFilter": "openOrders", "page": 2, "limit": 100}, False),
        ])

    def test_group_command(self):
        self.c.chat="-100123"
        self.c.users=set()
        sent=[]
        updates=[
            {"update_id":1,"message":{"chat":{"id":-100123},"from":{"id":11},"text":"/status@OtherBot"}},
            {"update_id":2,"message":{"chat":{"id":-100124},"from":{"id":11},"text":"/status@OurBot"}},
            {"update_id":3,"message":{"chat":{"id":-100123},"from":{"id":11},"text":"/status@OurBot","is_topic_message":True,"message_thread_id":9}},
        ]
        self.e.t=SimpleNamespace(call=lambda method,data:updates,send=lambda text,thread_id=None:sent.append((text,thread_id)))
        self.e.commands("OurBot")
        self.assertEqual(len(sent),1)
        self.assertEqual(sent[0][1],9)
        self.assertEqual(self.s.meta("telegram_offset"),"4")

    def test_group_allowlist(self):
        self.c.chat="-100123"
        self.c.users={"12"}
        sent=[]
        updates=[{"update_id":1,"message":{"chat":{"id":-100123},"from":{"id":11},"text":"/status"}}]
        self.e.t=SimpleNamespace(call=lambda method,data:updates,send=lambda text,thread_id=None:sent.append(text))
        self.e.commands("OurBot")
        self.assertEqual(sent,[])

    def test_remove_stale_webhook_without_dropping_updates(self):
        from alerty import ensure_polling
        calls=[]
        def call(method,data):
            calls.append((method,data))
            if method=="getWebhookInfo":
                return {"url":"https://old.example" if len(calls)==1 else ""}
            return True
        self.assertTrue(ensure_polling(SimpleNamespace(call=call),True))
        self.assertEqual(calls[1],("deleteWebhook",{"drop_pending_updates":False}))

    def test_webhook_opt_out(self):
        from alerty import ensure_polling
        calls=[]
        def call(method,data):
            calls.append(method)
            return {"url":"https://old.example"}
        self.assertFalse(ensure_polling(SimpleNamespace(call=call),False))
        self.assertEqual(calls,["getWebhookInfo"])


class ExtraCatalogTest(unittest.TestCase):
    def setUp(self):
        from alerty import ExtraCatalog
        self.tmp = tempfile.TemporaryDirectory()
        self.s = Store(Path(self.tmp.name))
        self.responses = []
        self.calls = []
        def request(url, **kwargs):
            self.calls.append((url, kwargs))
            response = self.responses.pop(0)
            if isinstance(response, Exception):
                raise response
            return {"data": response}
        self.api = SimpleNamespace(token="dummy", expires=float("inf"),
            base="https://example.invalid/", cfg=SimpleNamespace(cloud="1"),
            http=SimpleNamespace(request=request))
        self.extra = ExtraCatalog(self.s, self.api)
        self.at = now()
    def tearDown(self):
        self.s.db.close()
        self.tmp.cleanup()
    def test_pagination_atomic_and_no_sensitive_fields(self):
        self.responses.extend([[{"id":i, "name":"Test", "email":"private"} for i in range(100)],
                               [{"id":100,"name":"Other"}]])
        self.extra.step(self.at)
        self.assertEqual(self.s.all("categories"), [])
        self.extra.step(self.at+timedelta(minutes=1))
        self.assertEqual(len(self.calls), 1)
        self.extra.step(self.at+timedelta(minutes=3))
        self.assertEqual(len(self.s.all("categories")),101)
        self.assertNotIn("email", self.s.get("categories","1"))
        self.assertEqual(self.s.meta("extra_status:categories"),"ok")
        self.assertFalse(self.calls[0][1]["retry"])
    def test_failure_retains_snapshot(self):
        with self.s.db:
            self.s.put("categories","1",{"id":1,"name":"Old"})
        self.responses.extend([[{"id":i} for i in range(100)], RuntimeError()])
        self.extra.step(self.at)
        self.extra.step(self.at+timedelta(minutes=3))
        self.assertEqual(self.s.get("categories","1")["name"],"Old")
        self.assertEqual(self.s.meta("extra_status:categories"),"error:RuntimeError")
    def test_warehouse_endpoints(self):
        with self.s.db:
            self.s.put("warehouses","123",{"id":123,"enabled":True})
        self.assertIn("warehouses/123/products", self.extra.endpoints())

if __name__=="__main__":
    unittest.main()
