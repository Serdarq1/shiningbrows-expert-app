import os
import unittest
from unittest.mock import MagicMock, patch
from flask import Flask
import rewards


class RewardTests(unittest.TestCase):
    def setUp(self):
        app = Flask("test")
        app.secret_key = "test-key"
        self.db = MagicMock()
        self.viewer = {"id": 5, "role": "expert"}
        rewards.register(app, lambda: self.viewer, lambda: self.db)
        self.client = app.test_client()
        with self.client.session_transaction() as session:
            session["student_id"] = 5
        self.contact = {"phone": "+905321234567", "email": "test@example.org"}
        self.db.rpc.return_value.execute.return_value.data = [self.contact]
        self.match = dict(client_id="10000000-0000-4000-8000-000000000000",
                          balance=0, email_match=True, client_name="Test")
        self.saved = self.db.table.return_value.select.return_value.eq.return_value.execute.return_value
        self.saved.data = [{"client_id": self.match["client_id"], "approved_phone": self.contact["phone"]}]
        env = patch.dict(os.environ, SHINING_REWARDS_TOKEN="a"*40)
        env.start()
        self.addCleanup(env.stop)
        lookup = patch.object(rewards, "lookup", return_value=self.match)
        self.lookup = lookup.start()
        self.addCleanup(lookup.stop)

    def test_owner_only_and_zero(self):
        response = self.client.get("/api/rewards/5?phone=another")
        self.assertEqual(response.json, {"balance": 0})
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.db.rpc.assert_called_once_with("expert_reward_identity", {"p_id": 5})
        self.lookup.assert_called_once_with(self.contact, "a"*40)
        self.db.table.return_value.upsert.assert_called_once()

    def test_not_other_expert_or_master_or_guest(self):
        for role in ("expert", "master"):
            self.viewer["role"] = role
            self.assertEqual(self.client.get("/api/rewards/8").status_code, 403)
            self.assertEqual(self.client.post("/api/rewards/5").status_code, 403)
        with self.client.session_transaction() as session:
            session["guest"] = True
        self.assertEqual(self.client.get("/api/rewards/5").status_code, 401)
        self.assertEqual(self.client.get("/api/rewards/8").json, {})
        self.db.rpc.assert_not_called()
        self.lookup.assert_not_called()

    def test_phone_requires_admin_and_same_candidate(self):
        self.match["email_match"] = False
        self.assertEqual(self.client.get("/api/rewards/5").json, {})
        self.viewer.update(id=8, role="admin")
        result = self.client.get("/api/rewards/5").json
        self.assertEqual(result["candidate"], "Test")
        self.assertNotIn("balance", result)
        headers = {"X-Reward-Confirmation": result["confirmation"]}
        self.assertEqual(self.client.post("/api/rewards/6", headers=headers).status_code, 409)
        self.contact["phone"] = "+905321234568"
        self.assertEqual(self.client.post("/api/rewards/5", headers=headers).status_code, 409)
        self.db.table.assert_not_called()
        self.contact["phone"] = "+905321234567"
        self.assertEqual(self.client.post("/api/rewards/5", headers=headers).json, {"balance": 0})
        self.contact.update(self.db.table.return_value.upsert.call_args.args[0])
        self.viewer.update(id=5, role="expert")
        self.match["balance"] = 120
        self.assertEqual(self.client.get("/api/rewards/5").json, {"balance": 120})
        self.contact["phone"] = "+905321234568"
        self.assertEqual(self.client.get("/api/rewards/5").json, {})

    def test_concurrent_different_link_does_not_disclose(self):
        self.saved.data = [{"client_id": "different"}]
        result = self.client.get("/api/rewards/5")
        self.assertEqual(result.status_code, 409)
        self.assertEqual(result.json, {})

    def test_no_reassignment_or_fabricated_balance(self):
        self.contact["client_id"] = "other"
        self.assertEqual(self.client.get("/api/rewards/5").json, {})
        self.lookup.return_value = None
        self.assertEqual(self.client.get("/api/rewards/5").json, {})
        self.lookup.side_effect = TimeoutError()
        response = self.client.get("/api/rewards/5")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json, {})
