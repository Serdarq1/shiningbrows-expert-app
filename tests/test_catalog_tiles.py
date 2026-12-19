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

    def test_product_galleries(self):
        from urllib.parse import quote, unquote
        db = MagicMock()
        rows = [{"name": name} for pair in PRODUCT_PAIRS for name in pair]
        db.table.return_value.select.return_value.execute.return_value.data = rows
        client = module.app.test_client()
        with patch.object(module, "supabase", db):
            catalog = client.get("/api/products").get_json()
        self.assertEqual(len(catalog), 16)
        seen = set()
        for product in catalog:
            name = product["name"]
            gallery = product["image_urls"]
            primary = product.get("image_url") or module.APP_BASE_URL + "/static/img/product-images/" + quote(name, safe="") + ".webp"
            self.assertEqual(gallery[0], primary)
            self.assertEqual([unquote(urlsplit(u).path.split("/")[-1]) for u in gallery],
                             [name + suffix + ".webp" for suffix in ("", " 2", " 3")])
            for url in gallery:
                with client.get(urlsplit(url).path) as resp:
                    self.assertEqual(resp.status_code, 200)
                    with Image.open(BytesIO(resp.data)) as img:
                        img.load()
                        self.assertEqual(img.format, "WEBP")
                        self.assertGreaterEqual(min(img.size), 600)
                    self.assertNotIn(resp.data, seen)
                    seen.add(resp.data)
        self.assertEqual(len(seen), 48)
