from datetime import datetime
from unittest import TestCase
from unittest.mock import patch, MagicMock
import anniversary
import app


class AnniversaryTests(TestCase):
    def test_istanbul_midnight(self):
        self.assertTrue(anniversary.active(datetime.fromisoformat("2026-12-31T23:59:59+03:00")))
        self.assertFalse(anniversary.active(datetime.fromisoformat("2027-01-01T00:00:00+03:00")))

    def test_campaign_visibility(self):
        db = MagicMock()
        banner = {"audience": "experts", "image_url": "https://example.org"+anniversary.BANNER,
                  "action_route": "/(tabs)/orders"}
        db.table.return_value.select.return_value.order.return_value.order.return_value.eq.return_value.execute.return_value.data = [banner]
        client = app.app.test_client()
        for user, active, count in [(None,True,0), ({"id":2,"country":"TR"},True,1),
                                    ({"id":2,"country":"TR"},False,0), ({"id":3,"country":"DE"}, True,0)]:
            with patch.object(app, "get_current_student", return_value=user), patch.object(
                    app, "supabase", db), patch.object(anniversary, "active", return_value=active):
                self.assertEqual(len(client.get("/api/banners").get_json()),count)
