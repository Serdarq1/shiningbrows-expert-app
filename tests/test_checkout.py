import json
import unittest
from urllib.parse import parse_qs
from unittest.mock import MagicMock, patch
from uuid import uuid4
from flask import Flask
import httpx
import iyzico_checkout as pay


class CheckoutTests(unittest.TestCase):
    def setUp(self):
        # Existing promo fixtures model normal checkout outside the holiday window.
        window = patch.object(pay.anniversary, "active", return_value=False)
        self.active = window.start()
        self.addCleanup(window.stop)
        self.app = Flask("checkout-tests")
        self.app.secret_key = "test-only-key"
        self.db = MagicMock()
        self.user = {"id": 9, "role": "expert", "email": "demo@example.com"}
        self.notify = MagicMock()
        pay.register(self.app, lambda: self.user, lambda: self.db, lambda u: True, self.notify, str)
        self.client = self.app.test_client()
        self.settings = ("sandbox", "demo", "test-secret")
        config = patch.object(pay, "config", return_value=self.settings)
        config.start()
        self.addCleanup(config.stop)
        self.items = [{"product_id": 7, "qty": 2, "name": "spoof", "price": 0.01}]
        self.db.table.return_value.select.return_value.in_.return_value.execute.return_value.data = [
            {"id": 7, "name": "Original", "price": "1.250,50 ₺"}]
        self.ref = str(uuid4())
        self.payment = dict(id=self.ref, mode="sandbox", token="xyz", amount=2501, student_id=9,
                            items=self.items, delivery={}, state="pending",created_at="2026-12-01T00:00:00Z")
        self.data = dict(token="xyz", price=2501, paidPrice="2501.00", currency="TRY", basketId=self.ref,
                         conversationId=self.ref, fraudStatus=1, paymentStatus="SUCCESS", paymentId="555")

    def login(self):
        with self.client.session_transaction() as s:
            s["student_id"] = 9

    @patch.object(pay, "provider")
    def test_invoice_checkout(self, provider):
        self.login()
        table = self.db.table.return_value
        invoice = dict(title="Example Ltd", tax_number="0123456789", tax_office="Konak",
                       email="bill@example.org", city="İzmir", district="Konak", address="Invoice street 12")
        delivery = dict(name="Demo Person", phone="0532 111 22 33", city="Ankara", address="Shipping street 8")
        provider.return_value = {"token": "xyz", "paymentPageUrl": "https://cpp.iyzipay.com/test"}
        for mode in ("live", "sandbox"):
            with patch.object(pay, "config", return_value=(mode, "demo", "secret")):
                attempt = self.client.post("/api/checkout/quote", json={"items": self.items}).json["attempt"]
                table.update.return_value.eq.return_value.eq.return_value.execute.return_value.data = [
                    dict(self.payment, mode=mode, delivery=dict(delivery, billing=invoice),
                         page_url="https://cpp.iyzipay.com/test")]
                req = dict(delivery, items=self.items, cents=250100, attempt=attempt, identity="12345678901")
                result = self.client.post("/api/checkout/start", json=dict(req, billing=invoice))
                self.assertEqual(result.status_code, 200)
                self.assertNotIn("billing", result.json["delivery"])
                payload = provider.call_args.args[2]
                record = table.insert.call_args.args[0]
                self.assertNotIn(req["identity"], str(record))
                self.assertNotIn(invoice["tax_number"], str(payload))
                if mode == "live":
                    self.assertEqual(payload["billingAddress"]["city"], "İzmir")
                    self.assertEqual(payload["shippingAddress"]["city"], "Ankara")
                    self.assertEqual(record["delivery"]["billing"], invoice)
                else:
                    self.assertNotIn("billing", record["delivery"])
                    self.assertNotIn("Invoice street", str(payload))

    def test_private(self):
        self.assertEqual(self.client.get("/api/checkout").status_code, 401)
        self.assertEqual(self.client.get("/api/checkout/preferences").status_code, 401)
        self.login()
        self.db.table.return_value.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value.data = []
        self.assertEqual(self.client.post("/api/checkout/status/"+self.ref).status_code, 404)

    @patch.object(pay, "provider")
    def test_anniversary_payment(self, provider):
        self.login()
        self.active.return_value = True
        table = self.db.table.return_value
        lookup = table.select.return_value.eq.return_value.limit.return_value.execute
        table.update.return_value.eq.return_value.eq.return_value.execute.return_value.data = [
            dict(self.payment, page_url="https://sandbox-cpp.iyzipay.com/test")]
        provider.return_value = {"token": "xyz", "paymentPageUrl": "https://sandbox-cpp.iyzipay.com/test"}
        address = dict(name="Private Recipient", phone="0532 111 22 33", address="Private address", city="İzmir")
        for rows, total in (([], 225090), ([{"student_id": 9}], 125050)):
            lookup.return_value.data = rows
            req = {"items": self.items, "discount_cents": 1, "student_id": 777}
            q = self.client.post("/api/checkout/quote", json=req).json
            self.assertEqual(q["cents"], total)
            self.assertEqual(q["discount_cents"], 250100-total)
            self.assertIsNone(q["promo_code"])
            r = self.client.post("/api/checkout/start", json={
                **address, **req, "cents":total, "attempt":q["attempt"]})
            self.assertEqual(r.status_code, 200)
            payload = provider.call_args.args[2]
            self.assertEqual(payload["paidPrice"], f"{total/100:.2f}")
            self.assertEqual(payload["basketItems"][0]["price"], payload["paidPrice"])
            self.assertEqual(table.insert.call_args.args[0]["discount_amount"], f"{(250100-total)/100:.2f}")
        self.active.return_value = False
        self.assertEqual(self.client.post("/api/checkout/start", json={
            **address, **req, "cents":total, "attempt":q["attempt"]}).status_code, 409)
        self.assertEqual(provider.call_count, 2)

    def test_lookup_failure_blocks_payment(self):
        self.login()
        self.active.return_value = True
        self.db.table.return_value.select.return_value.eq.return_value.limit.return_value.execute.side_effect = TimeoutError
        self.assertEqual(self.client.post("/api/checkout/quote", json={"items":self.items}).status_code,503)

    def test_anniversary_no_stacking(self):
        self.active.return_value = True
        with patch.object(pay, "apply_promo", return_value=("EXTRA", 2000, None)):
            for rate, expected in [(10, ("EXTRA", 2000, None)), (50, (None, 5000, None))]:
                with patch.object(pay.anniversary, "rate", return_value=rate):
                    self.assertEqual(pay.best_offer(self.db, self.user, 10000, "EXTRA"), expected)

    def test_server_pricing_and_free_shipping(self):
        self.login()
        r = self.client.post("/api/checkout/quote", json={"items": self.items})
        self.assertEqual(r.json["shipping"], 0)
        self.assertEqual(r.json["cents"], 250100)
        self.assertEqual(r.json["items"][0]["name"], "Original")
        for bad in ([], self.items*2, [{"product_id": 7, "qty": True}], [{"product_id": 7, "qty": -1}]):
            self.assertEqual(self.client.post("/api/checkout/quote", json={"items": bad}).status_code, 400)

    def test_delivery_and_stale_total(self):
        self.login()
        address = dict(name="Demo Tester", phone="0532 111 22 33", address="Test street no 123", city="İzmir")
        r = self.client.post("/api/checkout/delivery", json={**address, "identity":"redacted"})
        self.assertEqual(r.json["phone"], "+905321112233")
        self.assertNotIn("identity", r.json)
        r = self.client.post("/api/checkout/start", json={**address,"items": self.items, "cents": 1})
        self.assertEqual(r.status_code, 409)
        self.db.table.return_value.insert.assert_not_called()

    def test_verify_before_fulfilment(self):
        self.assertEqual(pay.payment_state(self.payment, self.data), "paid")
        for k, v in (("currency","USD"), ("token","bad"), ("paidPrice",1), ("price",1),("basketId","another")):
            with self.assertRaises(ValueError):
                pay.payment_state(self.payment, {**self.data, k:v})
        self.assertEqual(pay.payment_state(self.payment, {**self.data, "fraudStatus":0}), "review")
        self.assertEqual(pay.payment_state(self.payment, {**self.data, "fraudStatus":-1}), "failed")

    @patch.object(pay, "provider")
    def test_late_success_after_failure_and_expiry(self, provider):
        row, _, _ = self.release_fixture()
        provider.return_value = self.data
        for prior in ("failed", "expired"):
            row["state"] = prior
            r = self.client.post("/api/checkout/callback/"+self.ref, data={"token":"xyz"})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(provider.call_args.args[1], pay.DETAIL)
            self.assertEqual(self.db.rpc.call_args.args[1]["p_payment"], "555")
        self.assertEqual(self.db.rpc.call_count, 2)
        row["state"] = "paid"
        self.client.post("/api/checkout/callback/"+self.ref, data={"token":"xyz"})
        self.assertEqual(provider.call_count, 2)

    @patch.object(pay, "provider")
    def test_no_reopen_on_late_failure_or_mismatch(self, provider):
        row, _, _ = self.release_fixture()
        row["state"] = "failed"
        for response in (dict(self.data, paymentStatus="INIT"), dict(self.data, price=1),
                         dict(self.data, fraudStatus=0), dict(self.data, paymentStatus="FAILURE")):
            provider.return_value = response
            self.client.post("/api/checkout/callback/"+self.ref, data={"token":"xyz"})
        self.db.rpc.assert_not_called()
        self.db.table.return_value.update.assert_not_called()

    @patch.object(pay, "provider")
    def test_ticket_and_replay(self, provider):
        path = "/api/checkout/reconcile"
        self.assertEqual(self.client.post(path).status_code, 403)
        row, _, _ = self.release_fixture()
        row.update(mode="live", state="failed")
        headers = {"X-Checkout-Ticket": str(uuid4())}
        provider.return_value = self.data
        ticket, complete, spent = MagicMock(), MagicMock(), MagicMock()
        ticket.execute.return_value.data = self.ref
        complete.execute.return_value.data = "order"
        spent.execute.return_value.data = None
        self.db.rpc.side_effect = [ticket, complete, spent]
        with patch.object(pay, "config", return_value=("live","demo","test")):
            self.assertEqual(self.client.post(path, headers=headers).status_code, 204)
            self.assertEqual(self.client.post(path, headers=headers).status_code, 403)
        self.notify.assert_called_once()
        provider.assert_called_once()
        self.assertEqual(provider.call_args.args[1], pay.DETAIL)

    def test_decline_requires_matching_signed_post_callback_checks(self):
        from datetime import datetime, timezone, timedelta
        now = datetime.now(timezone.utc)
        row = dict(self.payment, state="review")
        failure = dict(self.data, paymentStatus="FAILURE", signature="already-verified")
        def decide(data, seconds):
            return pay.verification_update(row, data, "failed", now + timedelta(seconds=seconds))
        self.assertEqual(decide(failure, 0)["state"], "review")
        row["callback_seen_at"] = now.isoformat()
        row.update(decide(failure, 0))
        self.assertEqual(decide(failure, 89)["state"], "review")
        for change in (dict(signature=None), dict(paymentId="different"), dict(price=1),
                       dict(paymentStatus="SUCCESS", fraudStatus=-1)):
            self.assertEqual(decide(dict(failure, **change), 120)["state"], "review")
        self.assertEqual(decide(failure, 90)["state"], "failed")
        for state in ("expired","pending","review"):
            self.assertEqual(pay.verification_update(row, {}, state, now)["state"], "review")

    @patch.object(pay, "provider")
    def test_early_failure_then_successful_3ds_callback(self, provider):
        row, claim, _ = self.release_fixture()
        table = self.db.table.return_value
        table.update.return_value.eq.return_value.eq.return_value.execute.side_effect = (
            lambda: row.update(table.update.call_args.args[0]))
        provider.side_effect = [dict(self.data, paymentStatus="FAILURE"), self.data]
        result = self.client.post("/api/checkout/status/"+self.ref)
        self.assertEqual(result.json["state"], "review")
        self.assertIsNone(result.json["url"])
        self.db.rpc.assert_not_called()
        def settle():
            row.update(state="paid", order_id="TEST")
            return MagicMock(data="TEST")
        self.db.rpc.return_value.execute.side_effect = settle
        reply = self.client.post("/api/checkout/callback/"+self.ref, data={"token":"xyz"})
        self.assertIn("Ödeme onaylandı", reply.get_data(as_text=True))
        self.assertEqual(self.db.rpc.call_count, 1)
        claim.assert_not_called()

    def test_forged_callback(self):
        self.db.table.return_value.select.return_value.eq.return_value.limit.return_value.execute.return_value.data=[self.payment]
        r=self.client.post("/api/checkout/callback/"+self.ref,data={"token":"wrong"})
        self.assertEqual(r.status_code,400)
        self.db.rpc.assert_not_called()

    @patch.object(pay.httpx, "post")
    def test_signed_result(self, post):
        data = {**self.data,"status":"success"}
        data["signature"]=pay.digest("test-secret",f"SUCCESS:555:TRY:{self.ref}:{self.ref}:2501:2501:xyz")
        for valid in (True,False):
            post.return_value=httpx.Response(200,json=data,request=httpx.Request("POST","https://example.com"))
            if valid:
                result=pay.provider(self.settings,pay.DETAIL,{"conversationId":self.ref})
                self.assertEqual(result["paymentId"],"555")
            else:
                with self.assertRaises(ValueError):
                    pay.provider(self.settings,pay.DETAIL,{"conversationId":self.ref})
            data["price"]=99

    def test_no_fake_provider_redirects(self):
        self.assertFalse(pay.valid_page("https://iyzipay.com.example.com/"))
        self.assertFalse(pay.valid_page("http://sandbox-cpp.iyzipay.com/"))
        self.assertTrue(pay.valid_page("https://sandbox-cpp.iyzipay.com/"))

    @patch.object(pay, "provider")
    def test_sandbox_start_and_callback(self, provider):
        self.login()
        table = self.db.table.return_value
        table.update.return_value.eq.return_value.eq.return_value.execute.return_value.data = [
            dict(self.payment, page_url="https://sandbox-cpp.iyzipay.com/test")]
        provider.return_value = {"token": "xyz", "paymentPageUrl": "https://sandbox-cpp.iyzipay.com/test"}
        address = dict(name="Private Recipient", phone="0532 111 22 33", address="Private address", city="İzmir")
        attempt = self.client.post("/api/checkout/quote", json={"items": self.items}).json["attempt"]
        r = self.client.post("/api/checkout/start", json={**address, "items": self.items, "cents": 250100, "attempt":attempt})
        self.assertEqual(r.status_code, 200)
        payload = provider.call_args.args[2]
        self.assertEqual(payload["paidPrice"], "2501.00")
        self.assertNotIn("Private", str(payload))
        self.assertNotIn(self.user["email"], str(payload))
        self.assertNotIn("identityNumber", str(table.insert.call_args))
        provider.return_value = self.data
        table.select.return_value.eq.return_value.limit.return_value.execute.return_value.data = [self.payment]
        r = self.client.post("/api/checkout/callback/"+self.ref, data={"token": "xyz"})
        self.assertEqual(r.status_code, 200)
        self.db.rpc.assert_called_once()
        self.notify.assert_not_called()

    @patch.object(pay, "provider", side_effect=httpx.ReadTimeout("test"))
    def test_timeout_does_not_allow_second_charge(self, provider):
        table = self.db.table.return_value
        table.select.return_value.eq.return_value.limit.return_value.execute.return_value.data = [self.payment]
        r = self.client.post("/api/checkout/callback/"+self.ref, data={"token": "xyz"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(table.update.call_args.args[0]["state"], "review")
        self.assertIn("callback_seen_at", table.update.call_args.args[0])
        self.assertNotIn("tamamlanamadı", r.get_data(as_text=True))
        self.db.rpc.assert_not_called()

    @patch.object(pay, "provider", side_effect=httpx.ReadTimeout("test"))
    def test_status_timeout_returns_503_and_keeps_payment_active(self, provider):
        self.login()
        table = self.db.table.return_value
        table.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value.data = [
            dict(self.payment)
        ]
        table.select.return_value.eq.return_value.limit.return_value.execute.return_value.data = [
            dict(self.payment)
        ]
        r = self.client.post("/api/checkout/status/" + self.ref)
        self.assertEqual(r.status_code, 503)
        table.update.assert_not_called()

    def release_fixture(self):
        from datetime import datetime, timezone
        self.login()
        row = dict(self.payment, order_id=None, created_at=datetime.now(timezone.utc).isoformat())
        table = self.db.table.return_value
        table.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value.data = [row]
        table.select.return_value.eq.return_value.limit.return_value.execute.return_value.data = [row]
        claim = table.update.return_value.eq.return_value.eq.return_value.eq.return_value.is_.return_value.execute
        claim.return_value.data = [dict(row, released_at="now", page_url=None)]
        return row, claim, "/api/checkout/release/" + self.ref

    @patch.object(pay, "provider")
    def test_edit_verified_unpaid_cart_and_repeat(self, provider):
        row, claim, path = self.release_fixture()
        for reply in ({"status": "no_payment"}, {"status": "success", "paymentStatus": "INIT"}):
            provider.return_value = dict(reply, conversationId=self.ref, token="xyz")
            result = self.client.post(path)
            self.assertEqual(result.json["state"], "released")
            self.assertIsNone(result.json["url"])
            self.assertEqual(result.json["items"], row["items"])
        row["released_at"] = "now"
        self.assertEqual(self.client.post(path).json["state"], "released")
        self.assertEqual(provider.call_count, 2)
        self.assertEqual(claim.call_count, 2)

    @patch.object(pay, "provider")
    def test_edit_refuses_3ds_unknown_and_wrong_owner(self, provider):
        row, claim, path = self.release_fixture()
        for status in ("INIT_THREEDS", "CALLBACK_THREEDS"):
            provider.return_value = dict(status="success", paymentStatus=status, conversationId=self.ref, token="xyz")
            table = self.db.table.return_value
            read = table.select.return_value.eq.return_value.limit.return_value.execute
            read.return_value.data = [dict(row, state="review")]
            reply = self.client.post(path)
            self.assertEqual(table.update.call_args.args[0]["state"], "review")
            self.assertEqual(reply.json["state"], "review")
            self.assertIsNone(reply.json["url"])
        provider.side_effect = httpx.ReadTimeout("test")
        self.assertEqual(self.client.post(path).status_code, 503)
        for status in ("review", "paid", "starting"):
            row["state"] = status
            self.assertEqual(self.client.post(path).json["state"], status)
        table = self.db.table.return_value
        table.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value.data = []
        self.assertEqual(self.client.post(path).status_code, 404)
        table.select.return_value.eq.return_value.eq.assert_called_with("student_id", 9)
        claim.assert_not_called()

    @patch.object(pay, "provider")
    def test_edit_loses_race_to_paid_callback(self, provider):
        row, claim, path = self.release_fixture()
        provider.return_value = dict(status="no_payment", token="xyz", conversationId=self.ref)
        def paid_before_claim():
            row.update(state="paid", order_id="TEST")
            return MagicMock(data=[])
        claim.side_effect = paid_before_claim
        self.assertEqual(self.client.post(path).json["state"], "paid")

    @patch.object(pay, "provider")
    def test_released_payment_still_handles_late_callback(self, provider):
        row, _, _ = self.release_fixture()
        row.update(released_at="now", page_url=None)
        provider.return_value = self.data
        self.db.rpc.return_value.execute.return_value.data = "TEST"
        self.client.post("/api/checkout/callback/" + self.ref, data={"token": "xyz"})
        self.db.rpc.assert_called_once_with("complete_expert_payment", {
            "p_id": self.ref, "p_payment": "555", "p_amount": 2501, "p_mode": "sandbox"})

    def test_acknowledge_paid_receipt(self):
        self.login()
        table = self.db.table.return_value
        table.update.return_value.eq.return_value.eq.return_value.eq.return_value.execute.return_value.data = []
        self.assertEqual(self.client.post("/api/checkout/acknowledge/" + self.ref).status_code, 404)
        table.update.return_value.eq.return_value.eq.return_value.eq.return_value.execute.return_value.data = [
            {"id": self.ref}
        ]
        r = self.client.post("/api/checkout/acknowledge/" + self.ref)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json["ok"])

    @patch.object(pay, "provider")
    def test_duplicate_attempt_returns_409(self, provider):
        self.login()
        table = self.db.table.return_value
        err = Exception("duplicate key")
        err.code = "23505"
        table.insert.return_value.execute.side_effect = err
        address = dict(name="Private Recipient", phone="0532 111 22 33", address="Private address", city="İzmir")
        attempt = self.client.post("/api/checkout/quote", json={"items": self.items}).json["attempt"]
        r = self.client.post(
            "/api/checkout/start",
            json={**address, "items": self.items, "cents": 250100, "attempt": attempt},
        )
        self.assertEqual(r.status_code, 409)
        provider.assert_not_called()

    @patch.object(pay.httpx, "post")
    def test_unpaid_init_detail_stays_pending_without_payment_id(self, post):
        init_payload = {
            "status": "success",
            "conversationId": self.ref,
            "token": "xyz",
            "paymentStatus": None,
            "paymentId": None,
            "currency": None,
            "basketId": None,
            "paidPrice": None,
            "price": None,
        }
        init_payload["signature"] = pay.digest("test-secret", f"::::{self.ref}:::xyz")
        post.return_value = httpx.Response(
            200, json=init_payload, request=httpx.Request("POST", "https://example.com")
        )
        result = pay.provider(self.settings, pay.DETAIL, {"conversationId": self.ref, "token": "xyz"})
        self.assertEqual(pay.payment_state(self.payment, result), "pending")

    @patch.object(pay.httpx, "post")
    def test_detail_5122_fresh_stays_pending_and_stale_expires(self, post):
        self.login()
        post.return_value = httpx.Response(
            200,
            json={"status": "failure", "errorCode": "5122", "errorMessage": "Ödeme bilgisi bulunamadı"},
            request=httpx.Request("POST", "https://example.com"),
        )
        table = self.db.table.return_value
        # Stale payment (from 2026-12-01) -> should expire cleanly
        stale = dict(self.payment)
        table.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value.data = [stale]
        table.select.return_value.eq.return_value.limit.return_value.execute.return_value.data = [
            dict(stale, state="expired")
        ]
        r = self.client.post("/api/checkout/status/" + self.ref)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json["state"], "expired")

        # Fresh payment (created just now) -> should stay pending so user can resume
        from datetime import datetime, timezone
        fresh = dict(
            self.payment,
            page_url="https://sandbox-cpp.iyzipay.com?token=xyz",
            created_at=datetime.now(timezone.utc).isoformat(),
        )
        table.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value.data = [fresh]
        table.select.return_value.eq.return_value.limit.return_value.execute.return_value.data = [fresh]
        r2 = self.client.post("/api/checkout/status/" + self.ref)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.json["state"], "pending")

    def test_discount_lines_exact_penny_sum(self):
        lines = [
            {"product_id": 1, "name": "A", "qty": 1, "unit_price": 33.33, "line_total": 33.33},
            {"product_id": 2, "name": "B", "qty": 1, "unit_price": 33.33, "line_total": 33.33},
            {"product_id": 3, "name": "C", "qty": 1, "unit_price": 33.34, "line_total": 33.34},
        ]
        out = pay.discount_lines(lines, 10000, 1500)
        total_cents = sum(int(round(x["line_total"] * 100)) for x in out)
        self.assertEqual(total_cents, 8500)
        self.assertTrue(all(x["line_total"] > 0 for x in out))

    @patch.object(pay, "provider")
    def test_promo_code_quote_and_start_percent(self, provider):
        self.login()
        promo_row = {
            "id": 1,
            "code": "SHINING20",
            "discount_type": "percent",
            "discount_value": 20,
            "min_order_amount": 1000,
            "max_uses": 50,
            "uses_count": 3,
            "expires_at": None,
            "active": True,
        }
        table = self.db.table.return_value
        table.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value.data = [
            promo_row
        ]
        r = self.client.post("/api/checkout/quote", json={"items": self.items, "promo_code": " shining20 "})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json["promo_code"], "SHINING20")
        self.assertEqual(r.json["subtotal_cents"], 250100)
        self.assertEqual(r.json["discount_cents"], 50020)
        self.assertEqual(r.json["cents"], 200080)

        table.update.return_value.eq.return_value.eq.return_value.execute.return_value.data = [
            dict(self.payment, amount="2000.80", page_url="https://sandbox-cpp.iyzipay.com/test")
        ]
        provider.return_value = {"token": "xyz", "paymentPageUrl": "https://sandbox-cpp.iyzipay.com/test"}
        address = dict(name="Private Recipient", phone="0532 111 22 33", address="Private address", city="İzmir")
        s = self.client.post(
            "/api/checkout/start",
            json={
                **address,
                "items": self.items,
                "cents": 200080,
                "promo_code": "SHINING20",
                "attempt": r.json["attempt"],
            },
        )
        self.assertEqual(s.status_code, 200)
        payload = provider.call_args.args[2]
        self.assertEqual(payload["paidPrice"], "2000.80")
        self.assertEqual(payload["price"], "2000.80")
        basket_sum = sum(float(b["price"]) for b in payload["basketItems"])
        self.assertAlmostEqual(basket_sum, 2000.80, places=2)

    def test_promo_code_rejects_expired_and_maxed(self):
        self.login()
        table = self.db.table.return_value
        table.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value.data = [
            {
                "id": 2,
                "code": "OLD10",
                "discount_type": "percent",
                "discount_value": 10,
                "min_order_amount": 0,
                "max_uses": None,
                "uses_count": 0,
                "expires_at": "2020-01-01T00:00:00Z",
                "active": True,
            }
        ]
        r = self.client.post("/api/checkout/quote", json={"items": self.items, "promo_code": "OLD10"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("süresi dolmuş", r.json["error"])

        table.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value.data = [
            {
                "id": 3,
                "code": "FULL10",
                "discount_type": "fixed",
                "discount_value": 250,
                "min_order_amount": 0,
                "max_uses": 5,
                "uses_count": 5,
                "expires_at": None,
                "active": True,
            }
        ]
        r2 = self.client.post("/api/checkout/quote", json={"items": self.items, "promo_code": "FULL10"})
        self.assertEqual(r2.status_code, 400)
        self.assertIn("limit", r2.json["error"])

    def test_admin_promo_crud_requires_admin(self):
        self.login()
        self.assertEqual(self.client.get("/api/promo-codes").status_code, 403)
        self.assertEqual(self.client.post("/api/admin/push", json={"title": "Hi", "body": "Sale!"}).status_code, 403)

        self.user["role"] = "admin"
        table = self.db.table.return_value
        table.insert.return_value.execute.return_value.data = [
            {"id": 10, "code": "VIP15", "discount_type": "percent", "discount_value": 15.0, "active": True}
        ]
        r = self.client.post(
            "/api/promo-codes",
            json={"code": "vip15", "discount_type": "percent", "discount_value": 15},
        )
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.json["code"], "VIP15")

    @patch.object(pay.httpx, "post")
    def test_admin_push_sends_and_cleans_invalid_tokens(self, post):
        self.login()
        self.user["role"] = "admin"
        table = self.db.table.return_value
        table.select.return_value.eq.return_value.execute.return_value.data = [
            {"student_id": 1, "push_token": "ExponentPushToken[validToken12345]"},
            {"student_id": 2, "push_token": "ExponentPushToken[staleToken67890]"},
            {"student_id": 3, "push_token": "bad-token"},
        ]
        post.return_value = httpx.Response(
            200,
            json={
                "data": [
                    {"status": "ok", "id": "ticket-1"},
                    {"status": "error", "details": {"error": "DeviceNotRegistered"}},
                ]
            },
            request=httpx.Request("POST", pay.EXPO_PUSH_URL),
        )
        r = self.client.post(
            "/api/admin/push",
            json={"title": "Sürpriz İndirim", "body": "VIP15 koduyla %15 indirim!", "promo_code": "VIP15"},
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json, {"sent": 1, "failed": 1, "total_recipients": 2})
        # Stale token should have been cleared
        table.update.assert_called_with({"push": False, "push_token": None})

    @patch.object(pay.httpx, "post")
    def test_admin_push_targeting_by_ids_and_filters(self, post):
        self.login()
        self.user["role"] = "admin"
        students_tbl = MagicMock()
        choices_tbl = MagicMock()
        students_rows = [
            {"id": 1, "name": "Ayşe", "city": "İstanbul", "country": "TR", "expert_status": "Master", "role": "student"},
            {"id": 2, "name": "Elif", "city": "Ankara", "country": "TR", "expert_status": "Shining Expert", "role": "student"},
            {"id": 3, "name": "Lena", "city": "Berlin", "country": "DE", "expert_status": "Master", "role": "student"},
        ]
        choice_rows = [
            {"student_id": 1, "push": True, "push_token": "ExponentPushToken[tokenOne111111]"},
            {"student_id": 2, "push": True, "push_token": "ExponentPushToken[tokenTwo222222]"},
            {"student_id": 3, "push": True, "push_token": "ExponentPushToken[tokenThree3333]"},
        ]
        students_tbl.select.return_value.order.return_value.execute.return_value.data = students_rows
        students_tbl.select.return_value.execute.return_value.data = students_rows
        choices_tbl.select.return_value.eq.return_value.execute.return_value.data = choice_rows
        self.db.table.side_effect = lambda name: students_tbl if name == "shining_brows_student_database" else choices_tbl

        rec = self.client.get("/api/admin/push/recipients")
        self.assertEqual(rec.status_code, 200)
        self.assertEqual(rec.json["summary"], {
            "total_experts": 3, "push_enabled_count": 3, "whatsapp_enabled_count": 0, "whatsapp_ready": False})
        self.assertEqual(rec.json["facets"]["statuses"], ["Master", "Shining Expert"])

        post.return_value = httpx.Response(
            200,
            json={"data": [{"status": "ok", "id": "t1"}]},
            request=httpx.Request("POST", pay.EXPO_PUSH_URL),
        )
        # 1) Individual selection
        r1 = self.client.post(
            "/api/admin/push",
            json={"title": "Özel Duyuru", "body": "Sadece Ayşe için", "student_ids": [1]},
        )
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.json["total_recipients"], 1)
        sent_payload = post.call_args.kwargs["json"]
        self.assertEqual([m["to"] for m in sent_payload], ["ExponentPushToken[tokenOne111111]"])

        # 2) Segment filter: country=TR & expert_status=Shining Expert
        r2 = self.client.post(
            "/api/admin/push",
            json={
                "title": "TR Kampanya",
                "body": "Sadece TR Shining Expert",
                "filters": {"country": "TR", "expert_status": "Shining Expert"},
            },
        )
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.json["total_recipients"], 1)
        sent_payload_2 = post.call_args.kwargs["json"]
        self.assertEqual([m["to"] for m in sent_payload_2], ["ExponentPushToken[tokenTwo222222]"])

    def test_whatsapp_phone(self):
        for raw, want in (("0532 111 22 33", "+905321112233"), ("+90 (532) 111-22-33", "+905321112233"),
                          ("5321112233", "+905321112233"), ("0049 151 23456789", "+4915123456789"),
                          ("+4915123456789", "+4915123456789"), ("151 2345678", None), ("", None), (None, None)):
            self.assertEqual(pay.whatsapp_phone(raw), want, raw)

    def test_admin_whatsapp_only_reaches_consenting_experts(self):
        self.login()
        send = {"body": "Bu akşama özel\nindirim!", "promo_code": "vip15"}
        self.assertEqual(self.client.post("/api/admin/whatsapp", json=send).status_code, 403)
        self.user["role"] = "admin"
        students, choices = MagicMock(), MagicMock()
        people = [
            {"id": 1, "name": "Ayşe Yılmaz", "phone": "+905321112233", "country": "TR"},
            {"id": 2, "name": "Elif", "phone": "+905329999999", "country": "TR"},  # changed phone after consent
            {"id": 3, "name": "Lena", "phone": "+4915123456789", "country": "DE"},
            {"id": 4, "name": "No consent", "phone": "+905324444444", "country": "TR"},
        ]
        students.select.return_value.execute.return_value.data = people
        students.select.return_value.order.return_value.execute.return_value.data = people
        choices.select.return_value.eq.return_value.execute.return_value.data = [
            {"student_id": 1, "phone": "+905321112233"}, {"student_id": 2, "phone": "+905328888888"},
            {"student_id": 3, "phone": "+4915123456789"}]
        self.db.table.side_effect = lambda n: students if n == "shining_brows_student_database" else choices
        with patch.object(pay, "whatsapp_config", return_value=None):
            self.assertEqual(self.client.post("/api/admin/whatsapp", json=send).status_code, 503)

        calls = []

        def twilio(request):
            calls.append({k: v[0] for k, v in parse_qs(request.content.decode()).items()})
            return httpx.Response(status[0], json={"sid": "SM1", "code": 63024})

        status = [201]
        real = httpx.Client
        cfg = ("AC1", "secret", "whatsapp:+15550001111", "HX1")
        with (patch.object(pay, "whatsapp_config", return_value=cfg),
              patch.object(pay.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(twilio), **kw))):
            rec = self.client.get("/api/admin/push/recipients").json
            self.assertEqual([r["id"] for r in rec["recipients"] if r["whatsapp_enabled"]], [1, 3])
            self.assertNotIn("+90532", str(rec))
            r = self.client.post("/api/admin/whatsapp", json=send)
            self.assertEqual(r.json, {"sent": 2, "failed": 0, "total_recipients": 2})
            self.assertEqual(sorted(c["To"] for c in calls), ["whatsapp:+4915123456789", "whatsapp:+905321112233"])
            tr = next(c for c in calls if "+90" in c["To"])
            self.assertEqual(json.loads(tr["ContentVariables"]),
                             {"1": "Ayşe", "2": "Bu akşama özel indirim! Promosyon kodun: VIP15"})
            self.assertEqual((tr["ContentSid"], tr["From"]), ("HX1", "whatsapp:+15550001111"))
            calls.clear()
            for target, reached in (({"student_ids": [3, 4]}, 1), ({"filters": {"country": "TR"}}, 1),
                                    ({"student_ids": []}, 0)):
                r = self.client.post("/api/admin/whatsapp", json={**send, **target})
                self.assertEqual(r.json["total_recipients"], reached)
            self.assertEqual(len(calls), 2)
            status[0] = 400
            self.assertEqual(self.client.post("/api/admin/whatsapp", json=send).status_code, 502)
            self.assertEqual(self.client.post("/api/admin/whatsapp", json={"body": "x"}).status_code, 400)

    def test_order_status_update_accepts_uuid_order_id(self):
        import app as srv

        order_uuid = "51808565-e25e-4c0d-b2c4-478448a8351c"
        orders_tbl = MagicMock()
        orders_tbl.update.return_value.eq.return_value.execute.return_value.data = [
            {"id": order_uuid, "status": "shipped"}
        ]
        client = srv.app.test_client()
        with (
            patch.object(srv, "get_current_student", return_value={"id": 1, "role": "admin"}),
            patch.object(srv, "supabase", MagicMock(table=MagicMock(return_value=orders_tbl))),
        ):
            r = client.post(f"/api/orders/{order_uuid}/status", json={"status": "shipped"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json["status"], "shipped")
        orders_tbl.update.assert_called_once_with({"status": "shipped"})
        orders_tbl.update.return_value.eq.assert_called_once_with("id", order_uuid)

    def test_admin_push_audiences_crud(self):
        self.login()
        self.assertEqual(self.client.get("/api/admin/push/audiences").status_code, 403)

        self.user["role"] = "admin"
        aud_tbl = MagicMock()
        saved_row = {"id": 7, "name": "İstanbul VIP", "student_ids": ["1", "2"], "created_at": "2026-12-21T06:00:00Z"}
        aud_tbl.insert.return_value.execute.return_value.data = [saved_row]
        aud_tbl.select.return_value.order.return_value.execute.return_value.data = [saved_row]
        self.db.table.return_value = aud_tbl

        bad = self.client.post("/api/admin/push/audiences", json={"name": "A", "student_ids": []})
        self.assertEqual(bad.status_code, 400)

        created = self.client.post(
            "/api/admin/push/audiences",
            json={"name": "İstanbul VIP", "student_ids": [1, "2", 1]},
        )
        self.assertEqual(created.status_code, 201)
        self.assertEqual(created.json["name"], "İstanbul VIP")

        listed = self.client.get("/api/admin/push/audiences")
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(len(listed.json["audiences"]), 1)

        deleted = self.client.delete("/api/admin/push/audiences/7")
        self.assertEqual(deleted.status_code, 200)
        self.assertTrue(deleted.json["ok"])

    def test_reward_points_plan_math_and_iyzico_floor(self):
        # Fractional discounted total: ₺1,746.50 (174650 cents), balance 2000
        # Full payment takes ceil(1746.50) = 1747 points -> ₺0 card
        full = pay.compute_points_plan(174650, 2, 2000, 1747)
        self.assertIsNone(full["error"])
        self.assertEqual(full["points_used"], 1747)
        self.assertEqual(full["points_discount_cents"], 174650)
        self.assertEqual(full["card_cents"], 0)
        self.assertTrue(full["can_pay_full"])

        # Partial payment leaving ₺0.50 (< ₺1.00 iyzico minimum) is rejected
        bad_rem = pay.compute_points_plan(174650, 2, 2000, 1746)
        self.assertIsNotNone(bad_rem["error"])

        # Partial payment leaving ₺1.50 (>= ₺1.00) succeeds
        ok_partial = pay.compute_points_plan(174650, 2, 2000, 1745)
        self.assertIsNone(ok_partial["error"])
        self.assertEqual(ok_partial["points_used"], 1745)
        self.assertEqual(ok_partial["points_discount_cents"], 174500)
        self.assertEqual(ok_partial["card_cents"], 150)

        # Insufficient balance rejected
        low = pay.compute_points_plan(174650, 2, 100, 500)
        self.assertIsNotNone(low["error"])

    def test_checkout_setup_handles_velora_outage_gracefully(self):
        self.login()
        self.db.table.return_value.select.return_value.eq.return_value.limit.return_value.execute.return_value.data = []
        self.db.table.return_value.select.return_value.eq.return_value.eq.return_value.in_.return_value.is_.return_value.is_.return_value.limit.return_value.execute.return_value.data = []
        with patch.object(pay.rewards, "resolve_verified_account", side_effect=RuntimeError("velora down")):
            r = self.client.get("/api/checkout")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json["rewards"], {"available": False, "linked": False, "balance": None})

    @patch.object(pay, "provider")
    def test_full_points_live_checkout_skips_iyzico_and_tckn(self, provider):
        self.login()
        client_uuid = str(uuid4())
        address = {"name": "Ayşe Yılmaz", "phone": "05321112233", "address": "Bağdat Cad No 10", "city": "İstanbul"}
        live_cfg = ("live", "live-key", "live-secret")

        with (
            patch.object(pay, "config", return_value=live_cfg),
            patch.object(pay.rewards, "resolve_verified_account", return_value={"client_id": client_uuid, "balance": 3000}),
            patch.object(pay.rewards, "commit_points", return_value={"ok": True, "status": "committed", "balance": 499}) as commit_mock,
        ):
            q = self.client.post("/api/checkout/quote", json={"items": self.items, "points": 2501})
            self.assertEqual(q.status_code, 200)
            self.assertEqual(q.json["cents"], 0)
            self.assertEqual(q.json["points_used"], 2501)
            self.assertEqual(q.json["points_discount_cents"], 250100)

            paid_row = {
                "id": self.ref,
                "student_id": 9,
                "mode": "live",
                "state": "paid",
                "amount": 0,
                "points_used": 2501,
                "points_discount": 2501.0,
                "points_state": "committed",
                "items": q.json["items"],
                "delivery": address,
                "page_url": None,
                "order_id": "2ee1e249-e0df-4b94-b01e-1b63115d7fc1",
            }
            self.db.rpc.return_value.execute.return_value.data = paid_row["order_id"]
            self.db.table.return_value.select.return_value.eq.return_value.limit.return_value.execute.return_value.data = [paid_row]

            # Notice: NO identity (TCKN) supplied! Should succeed cleanly for ₺0 points order.
            s = self.client.post(
                "/api/checkout/start",
                json={**address, "items": self.items, "points": 2501, "cents": 0, "attempt": q.json["attempt"]},
            )
            self.assertEqual(s.status_code, 200)
            self.assertEqual(s.json["state"], "paid")
            self.assertEqual(s.json["points_used"], 2501)
            provider.assert_not_called()
            commit_mock.assert_called_once()
            self.notify.assert_called_once()
            notify_user = self.notify.call_args.args[1]
            self.assertEqual(notify_user["order_points_used"], 2501)
            self.assertEqual(notify_user["order_points_discount"], 2501.0)

    @patch.object(pay, "provider")
    def test_full_points_sandbox_never_deducts_real_velora_points(self, provider):
        self.login()
        client_uuid = str(uuid4())
        address = {"name": "Ayşe Yılmaz", "phone": "05321112233", "address": "Bağdat Cad No 10", "city": "İstanbul"}
        with (
            patch.object(pay.rewards, "resolve_verified_account", return_value={"client_id": client_uuid, "balance": 3000}),
            patch.object(pay.rewards, "commit_points") as commit_mock,
            patch.object(pay.rewards, "hold_points") as hold_mock,
        ):
            q = self.client.post("/api/checkout/quote", json={"items": self.items, "points": 2501})
            self.assertEqual(q.status_code, 200)
            self.assertEqual(q.json["cents"], 0)
            paid_row = {
                "id": self.ref, "student_id": 9, "mode": "sandbox", "state": "paid", "amount": 0,
                "points_used": 2501, "points_discount": 2501.0, "points_state": "none",
                "items": q.json["items"], "delivery": address, "page_url": None, "order_id": "TEST-12345678",
            }
            self.db.rpc.return_value.execute.return_value.data = "TEST-12345678"
            self.db.table.return_value.select.return_value.eq.return_value.limit.return_value.execute.return_value.data = [paid_row]
            s = self.client.post(
                "/api/checkout/start",
                json={**address, "items": self.items, "points": 2501, "cents": 0, "attempt": q.json["attempt"]},
            )
            self.assertEqual(s.status_code, 200)
            self.assertEqual(s.json["state"], "paid")
            provider.assert_not_called()
            commit_mock.assert_not_called()
            hold_mock.assert_not_called()

    @patch.object(pay, "provider")
    def test_split_points_hold_release_on_init_failure_and_commit_on_paid(self, provider):
        self.login()
        client_uuid = str(uuid4())
        address = {"name": "Ayşe Yılmaz", "phone": "05321112233", "address": "Bağdat Cad No 10", "city": "İstanbul", "identity": "11111111111"}
        live_cfg = ("live", "live-key", "live-secret")

        with (
            patch.object(pay, "config", return_value=live_cfg),
            patch.object(pay.rewards, "resolve_verified_account", return_value={"client_id": client_uuid, "balance": 1000}),
            patch.object(pay.rewards, "hold_points", return_value={"ok": True, "status": "held", "balance": 500}) as hold_mock,
            patch.object(pay.rewards, "release_points", return_value={"ok": True, "status": "released", "balance": 1000}) as release_mock,
        ):
            q = self.client.post("/api/checkout/quote", json={"items": self.items, "points": 500})
            self.assertEqual(q.status_code, 200)
            self.assertEqual(q.json["points_used"], 500)
            self.assertEqual(q.json["cents"], 200100)
            # Basket items sum must equal card paidPrice (2001.00 TRY)
            self.assertAlmostEqual(sum(i["line_total"] for i in q.json["items"]), 2001.0, places=2)

            # 1) If iyzico INIT fails, held points MUST be released immediately
            provider.side_effect = httpx.ConnectError("down")
            fail_res = self.client.post(
                "/api/checkout/start",
                json={**address, "items": self.items, "points": 500, "cents": 200100, "attempt": q.json["attempt"]},
            )
            self.assertEqual(fail_res.status_code, 502)
            hold_mock.assert_called_once()
            release_mock.assert_called_once()

            # 2) If Velora rejects hold (insufficient), iyzico must NEVER be called
            hold_mock.reset_mock()
            provider.reset_mock()
            provider.side_effect = None
            hold_mock.return_value = {"ok": False, "status": "insufficient", "balance": 100}
            q2 = self.client.post("/api/checkout/quote", json={"items": self.items, "points": 500})
            low_res = self.client.post(
                "/api/checkout/start",
                json={**address, "items": self.items, "points": 500, "cents": 200100, "attempt": q2.json["attempt"]},
            )
            self.assertEqual(low_res.status_code, 409)
            provider.assert_not_called()

        # 3) On successful callback for a split held order, points are committed once
        held_row = {
            "id": self.ref, "student_id": 9, "mode": "live", "state": "pending", "amount": 2001.0,
            "points_used": 500, "points_discount": 500.0, "points_state": "held", "reward_client_id": client_uuid,
            "token": "xyz", "page_url": "https://sandbox-cpp.iyzipay.com/x",
            "items": self.items, "delivery": address, "created_at": "2026-12-30T10:00:00+00:00",
        }
        detail = {
            "status": "success", "paymentStatus": "SUCCESS", "fraudStatus": 1, "token": "xyz",
            "conversationId": self.ref, "basketId": self.ref, "currency": "TRY",
            "price": 2001.0, "paidPrice": 2001.0, "paymentId": "pay-999", "signature": "",
        }
        detail["signature"] = pay.digest("live-secret", f"SUCCESS:pay-999:TRY:{self.ref}:{self.ref}:2001:2001:xyz")
        self.db.table.return_value.select.return_value.eq.return_value.limit.return_value.execute.return_value.data = [held_row]
        self.db.rpc.return_value.execute.return_value.data = "order-uuid-123"
        with (
            patch.object(pay, "config", return_value=live_cfg),
            patch.object(pay, "provider", return_value=detail),
            patch.object(pay.rewards, "commit_points", return_value={"ok": True, "status": "committed"}) as commit_mock,
        ):
            cb = self.client.post("/api/checkout/callback/" + self.ref, data={"token": "xyz"})
            self.assertEqual(cb.status_code, 200)
            commit_mock.assert_called_once_with(client_uuid, self.ref, 500, "order-uuid-123")

    @patch.object(pay, "provider")
    def test_split_points_released_on_edit_cart_and_expired(self, provider):
        row, claim, _ = self.release_fixture()
        client_uuid = str(uuid4())
        row.update(
            mode="live",
            state="pending",
            amount=2001.0,
            points_used=500,
            points_discount=500.0,
            points_state="held",
            reward_client_id=client_uuid,
            page_url="https://cpp.iyzipay.com/x",
        )
        claim.return_value.data = [dict(row, released_at="now", page_url=None)]
        live_cfg = ("live", "live-key", "live-secret")
        provider.return_value = {"status": "no_payment", "token": "xyz", "conversationId": self.ref}
        with (
            patch.object(pay, "config", return_value=live_cfg),
            patch.object(pay.rewards, "release_points", return_value={"ok": True, "status": "released"}) as rel_mock,
        ):
            r = self.client.post("/api/checkout/release/" + self.ref)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json["state"], "released")
            rel_mock.assert_called_once_with(self.ref)

        # Also test expired checkout releases held points
        row.update(state="pending", released_at=None, points_state="held", created_at="2025-01-01T00:00:00+00:00")
        table = self.db.table.return_value
        table.update.return_value.eq.return_value.eq.return_value.execute.side_effect = (
            lambda: row.update(table.update.call_args.args[0])
        )
        with (
            patch.object(pay, "config", return_value=live_cfg),
            patch.object(pay.rewards, "release_points", return_value={"ok": True, "status": "released"}) as rel_mock2,
        ):
            r2 = self.client.post("/api/checkout/status/" + self.ref)
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(r2.json["state"], "expired")
            rel_mock2.assert_called_once_with(self.ref)

    def test_promo_and_points_stacking(self):
        self.login()
        client_uuid = str(uuid4())
        with (
            patch.object(pay, "best_offer", return_value=("VIP10", 25010, None)),
            patch.object(pay.rewards, "resolve_verified_account", return_value={"client_id": client_uuid, "balance": 1000}),
        ):
            # Subtotal 2501.00 - 250.10 promo = 2250.90 (225090 cents); minus 500 points = 1750.90 card
            q = self.client.post("/api/checkout/quote", json={"items": self.items, "promo_code": "VIP10", "points": 500})
            self.assertEqual(q.status_code, 200)
            self.assertEqual(q.json["promo_code"], "VIP10")
            self.assertEqual(q.json["discount_cents"], 25010)
            self.assertEqual(q.json["points_used"], 500)
            self.assertEqual(q.json["points_discount_cents"], 50000)
            self.assertEqual(q.json["cents"], 175090)

    def test_unverified_expert_cannot_spend_points(self):
        self.login()
        address = {"name": "Ayşe Yılmaz", "phone": "05321112233", "address": "Bağdat Cad No 10", "city": "İstanbul"}
        with patch.object(pay.rewards, "resolve_verified_account", return_value=None):
            q = self.client.post("/api/checkout/quote", json={"items": self.items, "points": 100})
            self.assertEqual(q.status_code, 400)
            s = self.client.post("/api/checkout/start", json={**address, "items": self.items, "points": 100, "cents": 240100})
            self.assertEqual(s.status_code, 409)

    def test_order_emails_include_points_breakdown_and_omit_mail_order(self):
        import os
        from jinja2 import Environment, FileSystemLoader
        tpl_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "templates", "emails")
        env = Environment(loader=FileSystemLoader(tpl_dir))
        base = {
            "logo_url": "https://example.com/logo.png",
            "customer_name": "Ayşe Yılmaz",
            "customer_email": "ayse@example.com",
            "customer_phone": "+905321112233",
            "paid_delivery": {"address": "Bağdat Cad No 10", "city": "İstanbul"},
            "invoice": [],
            "items": [{"name": "Kaş Vitamini", "qty": 1, "unit_price_text": "2.501,00 ₺", "line_total_text": "2.501,00 ₺"}],
            "total_qty": 1,
            "order_date": "30.12.2026 14:00",
            "subtotal_text": "2.501,00 ₺",
            "cta_url": "https://example.com/orders",
        }

        for tpl_name in ("order_customer.html", "order_admin.html"):
            tpl = env.get_template(tpl_name)
            # 1) 100% points order
            full_html = tpl.render(
                **base,
                order_id="SB-FULLPTS1",
                total_text="0,00 ₺",
                points_used=2501,
                points_used_text="2.501",
                points_discount_text="2.501,00 ₺",
                is_full_points=True,
            )
            self.assertIn("2.501 Puan", full_html)
            self.assertIn("Ödül puanı ile ödendi", full_html)
            self.assertNotIn("mail-order", full_html.lower())

            # 2) Split card + points order
            split_html = tpl.render(
                **base,
                order_id="SB-SPLITP01",
                total_text="2.001,00 ₺",
                points_used=500,
                points_used_text="500",
                points_discount_text="500,00 ₺",
                is_full_points=False,
            )
            self.assertIn("500 Puan", split_html)
            self.assertIn("2.001,00 ₺", split_html)
            self.assertNotIn("mail-order", split_html.lower())
            if tpl_name == "order_admin.html":
                self.assertIn("1 adet &middot; Birim: 2.501,00 ₺", split_html)
                self.assertIn("padding-right:16px", split_html)
                self.assertIn("padding-left:16px", split_html)
