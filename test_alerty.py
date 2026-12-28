import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from datetime import timedelta
from alerty import Store, Engine, Config, now, stamp, Dotypos, canceled, structural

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
        self.assertEqual(self.kinds(), [])

    def test_unlinked_similar_item_does_not_hide_void(self):
        self.apply_split(_relatedOrderItemId=None)
        self.assertEqual(self.kinds(), ["item_void"])

    def test_missing_order_link_does_not_hide_void(self):
        self.apply_split(source_order_id=None)
        self.assertEqual(self.kinds(), ["item_void"])

    def test_inactive_replacement_does_not_hide_void(self):
        self.apply_split(canceledDate=self.t)
        voids = [row["k"] for row in self.s.db.execute("SELECT k FROM events WHERE kind='item_void'")]
        self.assertTrue(any(key.startswith("item_void:2:") for key in voids))

    def test_mismatched_quantity_does_not_hide_void(self):
        self.apply_split(quantity=1)
        self.assertEqual(self.kinds(), ["item_void"])

    def test_void_after_split_on_destination(self):
        replacement = self.apply_split()
        self.apply(**{"order-items": [{**replacement, "canceledDate": self.t,
                                       "quantity": 0, "totalPriceWithVat": 0}]})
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
        from alerty import TZ
        report=self.e.report(now().astimezone(TZ).date())
        self.assertIn("Gotówka: 100.00",report)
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
