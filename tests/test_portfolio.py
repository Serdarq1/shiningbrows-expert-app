import io
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import app as module


class Query:
    def __init__(self, rows):
        self.rows = rows
        self.matches = list(rows)

    def select(self, *_): return self
    def order(self, *_, **kwargs): return self
    def limit(self, n):
        self.matches = self.matches[:n]
        return self

    def eq(self, key, value):
        self.matches = [r for r in self.matches if r.get(key) == value]
        return self

    def in_(self, key, values):
        str_vals = {str(v) for v in values}
        self.matches = [r for r in self.matches if str(r[key]) in str_vals]
        return self

    def update(self, values):
        self.changes = values
        return self

    def upsert(self, row, on_conflict):
        self.rows[:] = [r for r in self.rows if r[on_conflict] != row[on_conflict]] + [row]
        return self

    def execute(self):
        for row in self.matches:
            row.update(getattr(self, 'changes', {}))
        return SimpleNamespace(data=self.matches)


def fixture():
    db = MagicMock()
    db.rows = {
        'expert_portfolios': [],
        'shining_brows_student_database': [dict(id=7, name='Ayşe Işık', phone='private',
            address='private', email='private', expert_status='Shining Expert')],
        'photos': [dict(student_id=owner, id=i, image_url='https://example.org/%s.webp' % i)
                   for i, owner in enumerate([7, 7, 8, 7], 1)]
    }
    db.table.side_effect = lambda name: Query(db.rows[name])
    return db


class PortfolioTests(unittest.TestCase):
    def setUp(self):
        module.app.config.update(TESTING=True, SECRET_KEY='test')
        self.client = module.app.test_client()
        self.db = fixture()
        for mock in [patch.object(module, 'supabase', self.db),
                     patch.object(module, 'get_current_student', return_value=self.db.rows['shining_brows_student_database'][0])]:
            mock.start()
            self.addCleanup(mock.stop)
        self.payload = dict(media=['p:2', 'p:1'], services=['Henna', 'Custom'], custom_services=['Custom'], published=False)

    def test_ownership_and_photo_only_keys(self):
        for key in ['p:3', 'v:../7/test.mp4', 'v:' + 'a' * 32 + '.mp4', 'p:99']:
            result = self.client.put('/api/portfolio', json=dict(self.payload, media=[key]))
            self.assertEqual(result.status_code, 400)
        self.assertFalse(self.db.rows['expert_portfolios'])

    def test_visibility_and_order(self):
        slug = self.client.put('/api/portfolio', json=self.payload).json['slug']
        endpoint = '/api/public/portfolios/' + slug
        self.assertEqual(self.client.get(endpoint).status_code, 404)
        self.assertEqual(self.client.put('/api/portfolio', json=dict(self.payload, published=True)).json['slug'], slug)
        result = self.client.get(endpoint).json
        self.assertEqual(set(result), {'avatar', 'name', 'status', 'media', 'services', 'instagram'})
        self.assertIsNone(result['instagram'])
        self.assertEqual([v['url'].split('/')[-1] for v in result['media']], ['2.webp', '1.webp'])
        self.assertTrue(all(v['kind'] == 'image' for v in result['media']))
        self.db.rows['photos'].pop(0)
        self.assertEqual(len(self.client.get(endpoint).json['media']), 1)
        self.client.put('/api/portfolio', json=self.payload)
        self.assertEqual(self.client.get(endpoint).status_code, 404)

    def test_guest_access_denied(self):
        with self.client.session_transaction() as session:
            session['guest'] = True
        self.assertEqual(self.client.get('/api/portfolio').status_code, 401)
        self.assertEqual(self.client.put('/api/portfolio', json=self.payload).status_code, 401)

    def test_clip_endpoint_removed(self):
        clip = io.BytesIO(b'\x00\x00\x00 ftypisom' + bytes(64))
        result = self.client.post('/api/portfolio/clips', data={'clip': (clip, 'demo.mp4')})
        self.assertEqual(result.status_code, 404)

    def test_photo_uploader_rejects_disguised_mp4(self):
        disguised = io.BytesIO(b'\x00\x00\x00 ftypisom' + bytes(64))
        result = self.client.post('/api/photos', data={'photo': (disguised, 'fake.jpg', 'image/jpeg')})
        self.assertEqual(result.status_code, 400)

    def test_unpublish_minimal_payload(self):
        slug = self.client.put('/api/portfolio', json=dict(self.payload, published=True)).json['slug']
        self.assertEqual(self.client.put('/api/portfolio', json={'published': False}).status_code, 200)
        self.assertEqual(self.client.get('/api/public/portfolios/' + slug).status_code, 404)

    def test_public_portfolio_index(self):
        self.client.put('/api/portfolio', json=self.payload)
        self.assertEqual(self.client.get('/api/public/portfolios').json, [])
        slug = self.client.put('/api/portfolio', json=dict(self.payload, published=True)).json['slug']
        index = self.client.get('/api/public/portfolios').json
        self.assertEqual(index, [{'name': 'Ayşe Işık', 'slug': slug}])

    def test_instagram_normalization_and_validation(self):
        res = self.client.put('/api/portfolio', json=dict(self.payload, instagram='https://www.instagram.com/ayse.brows/?hl=tr', published=True))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json['instagram'], 'ayse.brows')
        slug = res.json['slug']
        self.assertEqual(self.client.get('/api/public/portfolios/' + slug).json['instagram'], 'ayse.brows')
        for bad in ['javascript:alert(1)', 'bad handle!', 'a' * 31]:
            self.assertEqual(self.client.put('/api/portfolio', json=dict(self.payload, instagram=bad)).status_code, 400)
