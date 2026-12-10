"""Hero banners: scheduling, link safety and admin validation. No database needed."""
from datetime import datetime, timedelta, timezone as dt_timezone

from django.test import SimpleTestCase

from .models import ShopBanner
from .serializers import AdminShopBannerSerializer, is_safe_link

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=dt_timezone.utc)


class BannerStatusTests(SimpleTestCase):
    def test_status_follows_active_flag_and_schedule(self):
        cases = [
            (dict(), "live"),
            (dict(is_active=False), "hidden"),
            (dict(starts_at=NOW + timedelta(hours=1)), "scheduled"),
            (dict(starts_at=NOW - timedelta(hours=1), ends_at=NOW + timedelta(hours=1)), "live"),
            (dict(ends_at=NOW), "ended"),
            (dict(is_active=False, starts_at=NOW + timedelta(days=1)), "hidden"),
        ]
        for fields, expected in cases:
            with self.subTest(fields=fields):
                self.assertEqual(ShopBanner(title="x", **fields).status(NOW), expected)


class SafeLinkTests(SimpleTestCase):
    def test_allows_shop_paths_and_web_links(self):
        for v in ["/shop/category/routers-gateways", "/shop/product/x?ref=banner", "https://wa.me/254100034307", "http://example.com"]:
            with self.subTest(v=v):
                self.assertTrue(is_safe_link(v))

    def test_blocks_scripts_and_protocol_relative_links(self):
        for v in ["javascript:alert(1)", "//evil.example", "/\\evil.example", "data:text/html,x", "shop/catalog", ""]:
            with self.subTest(v=v):
                self.assertFalse(is_safe_link(v))


class AdminBannerSerializerTests(SimpleTestCase):
    def valid(self, **over):
        data = {"title": "Starlink kits", "cta_label": "Shop", "cta_href": "/shop/category/starlink-satellite", "layout": "product", "theme": "ocean"}
        data.update(over)
        s = AdminShopBannerSerializer(data=data)
        return s.is_valid(), s.errors

    def test_accepts_a_product_banner(self):
        ok, errors = self.valid()
        self.assertTrue(ok, errors)

    def test_rejects_unsafe_link(self):
        ok, errors = self.valid(cta_href="javascript:alert(1)")
        self.assertFalse(ok)
        self.assertIn("cta_href", errors)

    def test_photo_layout_needs_an_image(self):
        ok, errors = self.valid(layout="photo", image="")
        self.assertFalse(ok)
        self.assertIn("image", errors)
        ok, _ = self.valid(layout="photo", image="https://cdn.example/banner.webp")
        self.assertTrue(ok)

    def test_end_must_follow_start(self):
        ok, errors = self.valid(starts_at="2026-12-20T00:00:00Z", ends_at="2026-12-19T00:00:00Z")
        self.assertFalse(ok)
        self.assertIn("ends_at", errors)

    def test_blank_headline_is_rejected(self):
        ok, errors = self.valid(title="   ")
        self.assertFalse(ok)
        self.assertIn("title", errors)

    def test_unknown_theme_is_rejected(self):
        ok, errors = self.valid(theme="neon")
        self.assertFalse(ok)
        self.assertIn("theme", errors)
