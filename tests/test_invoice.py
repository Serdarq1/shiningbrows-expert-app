import os
import unittest
from unittest.mock import MagicMock, patch
from werkzeug.exceptions import BadRequest
import app as srv
from billing import parse_billing

BILL = dict(title="Demo & Ltd", tax_number="0123456789", tax_office="Örnek",
            address="Test sokağı 12", city="İzmir", district="Konak", email="invoice@example.org")
ENV = dict(ADMIN_ORDER_PHONE="+905000000000", TWILIO_SMS_NUMBER="test",
           TWILIO_ACCOUNT_SID="demo", TWILIO_AUTH_TOKEN="unused")


class InvoiceTests(unittest.TestCase):
    def test_validation(self):
        self.assertIsNone(parse_billing(None))
        self.assertEqual(parse_billing(dict(BILL, extra="ignored")), BILL)
        self.assertEqual(parse_billing(dict(BILL, tax_number="12345678901"))["tax_number"], "12345678901")
        for invalid in ({}, [], dict(BILL, email="bad"), dict(BILL, tax_number="123"),
                        dict(BILL, district=" "), dict(BILL, tax_number="1" * 12)):
            with self.assertRaises(BadRequest):
                parse_billing(invalid)

    @patch.dict(os.environ, ENV)
    @patch.object(srv, "send_resend_email")
    @patch.object(srv, "TwilioClient")
    def test_admin_only(self, client, send):
        with srv.app.test_request_context():
            srv.send_order_emails("order1234", dict(name="Demo", email="buyer@example.org",
                                  paid_delivery={"address": "shipping"}, order_billing=BILL), [], 10, 1)
        self.assertEqual(send.call_count, 2)
        self.assertNotIn(BILL["tax_number"], send.call_args_list[0].args[2])
        admin = send.call_args_list[1].args
        self.assertEqual(admin[0], srv.ADMIN_ORDER_EMAIL)
        sms = client.return_value.messages.create.call_args.kwargs
        self.assertEqual(sms["to"], ENV["ADMIN_ORDER_PHONE"])
        for value in BILL.values():
            self.assertIn(value.replace("&", "&amp;"), admin[2])
            self.assertIn(value, sms["body"])

    @patch.dict(os.environ, ENV)
    @patch.object(srv, "TwilioClient")
    def test_sms_failure(self, client):
        client.return_value.messages.create.side_effect = TimeoutError()
        self.assertFalse(srv.notify_invoice_sms("SB-test", BILL, True))
        with patch.dict(os.environ, {"ADMIN_ORDER_PHONE": ""}):
            self.assertFalse(srv.notify_invoice_sms("SB-test", BILL, True))
        client.assert_called_once()

    @patch.dict(os.environ, ENV)
    @patch.object(srv, "TwilioClient")
    @patch.object(srv, "send_resend_email", return_value={"ok": True})
    def test_manual_order(self, send, sms):
        sms.return_value.messages.create.return_value.sid = "demo-sid"
        db = MagicMock()
        insert = db.table.return_value.insert
        insert.return_value.execute.return_value.data = [{"id": "order-1"}]
        student = dict(role="expert", id=9, name="Demo", phone="+905000000001", email="buyer@example.org")
        payload = dict(order="1 × demo", items=[dict(qty=1, product_id=1)], total_qty=1)
        with patch.object(srv, "supabase", db), patch.object(srv, "get_current_student", return_value=student), \
                patch.object(srv, "price_order_items", return_value=([], 10)):
            client = srv.app.test_client()
            bad = client.post("/api/orders", json=dict(payload, billing={}))
            self.assertEqual(bad.status_code, 400)
            insert.assert_not_called()
            res = client.post("/api/orders", json=dict(payload, billing=BILL))
            self.assertEqual(res.status_code, 200)
            self.assertTrue(res.json["sms"])
            self.assertEqual(insert.call_args.args[0]["billing"], BILL)
            self.assertNotIn(BILL["tax_number"], res.text)
            self.assertIn(BILL["tax_number"], send.call_args.args[2])
            for call in sms.return_value.messages.create.call_args_list:
                if call.kwargs["to"] == student["phone"]:
                    self.assertNotIn(BILL["tax_number"], call.kwargs["body"])
            res = client.post("/api/orders", json=payload)
            self.assertEqual(res.status_code, 200)
            self.assertNotIn("billing", insert.call_args.args[0])

    def test_paid_history(self):
        for role, uid in [("admin", 1), ("master", 2), ("expert", 9)]:
            orders, payments, users = MagicMock(), MagicMock(), MagicMock()
            db = MagicMock()
            db.table.side_effect = {"orders": orders, "expert_payments": payments,
                                    "shining_brows_student_database": users}.__getitem__
            query = orders.select.return_value.order.return_value.range.return_value
            query.eq.return_value = query
            query.execute.return_value.data = [{"id": "123", "student_id": 9}]
            payments.select.return_value.eq.return_value.eq.return_value.in_.return_value.execute.return_value.data = [
                dict(order_id="123", student_id=9, amount=50, delivery=dict(name="Demo", billing=BILL))]
            with patch.object(srv, "supabase", db), patch.object(srv, "get_current_student", return_value=dict(id=uid, role=role)):
                response = srv.app.test_client().get("/api/orders")
            self.assertEqual(response.status_code, 200)
            self.assertEqual("billing" in orders.select.call_args.args[0], role == "admin")
            self.assertEqual(BILL["tax_number"] in response.text, role == "admin")
            self.assertNotIn("billing", response.json["items"][0].get("delivery", {}))
