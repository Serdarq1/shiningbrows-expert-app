import unittest
from io import BytesIO
from unittest.mock import MagicMock, patch
from urllib.parse import urlsplit

from PIL import Image
import app as module
from catalog_tiles import PRODUCT_PAIRS


class PackageTiles(unittest.TestCase):
    def test_only_packages_get_versioned_photos(self):
        client = module.app.test_client()
        db = MagicMock()
        rows = [{"name": n, "price": 100} for pair in PRODUCT_PAIRS for n in pair]
        db.table.return_value.select.return_value.execute.return_value.data = rows
        with patch.object(module, "supabase", db):
            catalog = client.get("/api/products").get_json()
        self.assertEqual(len(catalog), 16)
        for single, bundle in zip(catalog[::2], catalog[1::2]):
            self.assertNotIn("image_url", single)
            self.assertNotIn("price", bundle)
            response = client.get(urlsplit(bundle["image_url"]).path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.mimetype, "image/webp")
            self.assertEqual(urlsplit(bundle["image_url"]).query, "v=2")
            legacy = client.get("/catalog/v1/" + bundle["name"] + ".webp")
            self.assertEqual(response.data, legacy.data)
            original = client.get("/static/img/product-images/" + single["name"] + ".webp")
            self.assertNotEqual(response.data, original.data)
            original.close()
            legacy.close()
            with Image.open(BytesIO(response.data)) as image:
                image.load()
                self.assertGreaterEqual(min(image.size), 600)
            response.close()
        self.assertEqual(client.get("/catalog/v1/Hybrid Remover.webp").status_code, 404)
        self.assertEqual(client.get("/catalog/v1/5+1 unknown.webp").status_code, 404)
