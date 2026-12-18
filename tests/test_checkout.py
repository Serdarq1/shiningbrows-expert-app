import unittest
from unittest.mock import MagicMock, patch
from uuid import uuid4
from flask import Flask
import httpx
import iyzico_checkout as pay


class CheckoutTests(unittest.TestCase):
    def setUp(self):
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

    def test_private(self):
        self.assertEqual(self.client.get("/api/checkout").status_code, 401)
        self.assertEqual(self.client.get("/api/checkout/preferences").status_code, 401)
        self.login()
        self.db.table.return_value.select.return_value.eq.return_value.eq.return_value.limit.return_value.execute.return_value.data = []
        self.assertEqual(self.client.post("/api/checkout/status/"+self.ref).status_code, 404)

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
        table.update.assert_not_called()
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
