import unittest
from unittest.mock import MagicMock, patch

import app as srv


class ShipmentTests(unittest.TestCase):
    def setUp(self):
        self.db = MagicMock()
        tables = {}
        self.db.table.side_effect = lambda name: tables.setdefault(name, MagicMock())
        for key, target, value in [
            ('supabase', srv, self.db),
            ('get_current_student', srv, MagicMock(return_value={'id': 7, 'role': 'admin'})),
            ('send_resend_email', srv, MagicMock(return_value={'ok': True})),
        ]:
            p = patch.object(target, key, value)
            p.start()
            self.addCleanup(p.stop)
        p = patch('iyzico_checkout.send_expo_push', return_value=(1, 0, []))
        self.push = p.start()
        self.addCleanup(p.stop)
        self.client = srv.app.test_client()
        self.db.table('orders').update.return_value.eq.return_value.execute.return_value.data = [
            {
                'id': 'abc12345',
                'status': 'shipped',
                'student_id': 99,
                'items': [{'name': 'Kaş & Kirpik Vitamini', 'qty': 2}],
            }
        ]
        self.profile = self.db.table('shining_brows_student_database').select.return_value
        self.profile.eq.return_value.limit.return_value.execute.return_value.data = [
            {'name': 'Test', 'email': 'buyer@example.com'}]
        self.prefs = self.db.table('expert_campaign_choices').select.return_value
        self.tokens = self.prefs.eq.return_value.eq.return_value.limit.return_value.execute.return_value
        self.tokens.data = [{'push_token': 'ExpoPushToken[example123]'}]
        self.log = self.db.table('expert_shipment_notifications')
        query = self.log.update.return_value
        for _ in range(4):
            query = query.eq.return_value
        query.execute.return_value.data = [{}]
        self.query = query
        self.delivery_log = self.db.table('expert_delivery_notifications')
        dquery = self.delivery_log.update.return_value
        for _ in range(4):
            dquery = dquery.eq.return_value
        dquery.execute.return_value.data = [{}]
        self.delivery_query = dquery

    def post(self, status='shipped'):
        return self.client.post('/api/orders/abc12345/status', json={'status': status})

    def test_buyer_only_and_repeat_claim_denied(self):
        self.assertEqual(self.post('kargoya verildi').status_code, 200)
        self.query.execute.return_value.data = []
        self.post()
        self.post('preparing')
        self.post('kargoda')
        self.profile.eq.assert_called_once_with('id', 99)
        self.prefs.eq.assert_called_once_with('student_id', 99)
        self.prefs.eq.return_value.eq.assert_called_once_with('push', True)
        srv.send_resend_email.assert_called_once()
        self.assertEqual(srv.send_resend_email.call_args.args[0], 'buyer@example.com')
        html = srv.send_resend_email.call_args.args[2]
        self.assertIn('SB-ABC12345', html)
        self.assertIn('Kaş &amp; Kirpik Vitamini', html)
        self.assertIn('Siparişlerimi Görüntüle', html)
        self.assertIn('/app/orders?orderId=abc12345', html)
        self.assertNotIn('/dashboard#urunler', html)
        self.push.assert_called_once()
        self.assertEqual(self.push.call_args.args[0], ['ExpoPushToken[example123]'])

    def test_delivered_sends_styled_email_and_push_once(self):
        self.assertEqual(self.post('ulaşıldı').status_code, 200)
        self.delivery_query.execute.return_value.data = []
        self.post('delivered')
        self.post('teslim edildi')
        srv.send_resend_email.assert_called_once()
        to_email, subject, html = srv.send_resend_email.call_args.args
        self.assertEqual(to_email, 'buyer@example.com')
        self.assertIn('Siparişiniz teslim edildi!', subject)
        self.assertIn('SB-ABC12345', html)
        self.assertIn('Teslim edildi', html)
        self.assertIn('Kaş &amp; Kirpik Vitamini', html)
        self.assertIn('Siparişlerimi Görüntüle', html)
        self.assertIn('/app/orders?orderId=abc12345', html)
        self.assertNotIn('/dashboard#urunler', html)
        self.push.assert_called_once()
        self.assertEqual(self.push.call_args.args[1], 'Siparişin teslim edildi!')
        self.assertEqual(self.push.call_args.args[3]['type'], 'order_delivered')

    def test_timeout_does_not_block_other_channel(self):
        srv.send_resend_email.side_effect = TimeoutError()
        self.assertEqual(self.post().status_code, 200)
        self.log.update.assert_any_call({'state': 'unconfirmed'})
        self.push.assert_called_once()

    def test_no_push_without_registration(self):
        self.tokens.data = []
        self.post()
        self.push.assert_not_called()
        srv.send_resend_email.assert_called_once()

    def test_other_status_and_unauthorized(self):
        self.post('preparing')
        self.post('cancelled')
        srv.get_current_student.return_value = {'id': 99, 'role': 'expert'}
        self.assertEqual(self.post().status_code, 403)
        self.assertEqual(self.post('delivered').status_code, 403)
        self.log.update.assert_not_called()
        self.delivery_log.update.assert_not_called()
        self.push.assert_not_called()
        srv.send_resend_email.assert_not_called()

    def test_open_app_orders_launcher_and_sanitization(self):
        r = self.client.get('/app/orders?orderId=abc12345')
        self.assertEqual(r.status_code, 200)
        body = r.get_data(as_text=True)
        self.assertIn('shiningbrows://history?orderId=abc12345', body)
        self.assertIn('apps.apple.com/app/id6758101995', body)
        self.assertIn('com.shiningbrowsacademy.experts', body)

        bad = self.client.get('/app/orders?orderId=%22%3E%3Cscript%3Ealert(1)%3C/script%3E')
        self.assertEqual(bad.status_code, 200)
        bad_body = bad.get_data(as_text=True)
        self.assertIn('"shiningbrows://history"', bad_body)
        self.assertNotIn('alert(1)', bad_body)
