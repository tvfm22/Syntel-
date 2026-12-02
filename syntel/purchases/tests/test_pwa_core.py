"""Tests for Kuker PWA core infrastructure: manifest, service worker, offline page, icons, and templates."""

import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from django.conf import settings
from django.template.loader import render_to_string
from django.test import Client
from PIL import Image

from purchases.models import Cafe, User


STATIC_ROOT_DIR = Path(settings.BASE_DIR) / "frontend" / "static"
TEMPLATES_DIR = Path(settings.BASE_DIR) / "frontend" / "templates"
ICONS_DIR = STATIC_ROOT_DIR / "pwa" / "icons"


@pytest.mark.django_db
class TestPWAManifest:
    def test_manifest_endpoint_unauthenticated(self):
        client = Client()
        response = client.get("/manifest.webmanifest")

        assert response.status_code == 200
        assert "application/manifest+json" in response["Content-Type"]

        data = json.loads(response.content.decode("utf-8"))
        assert data["name"] == "Kuker — مدیریت خرید و انبار"
        assert data["short_name"] == "Kuker"
        assert data["dir"] == "rtl"
        assert data["lang"] == "fa"
        assert data["display"] == "standalone"
        assert data["orientation"] == "portrait-primary"
        assert data["theme_color"] == "#8B5CF6"
        assert data["background_color"] == "#F4F6FB"
        assert data["start_url"] == "/?source=pwa"
        assert data["scope"] == "/"

        icons = {(icon["sizes"], icon["purpose"]): icon for icon in data["icons"]}
        assert ("192x192", "any") in icons
        assert ("512x512", "any") in icons
        assert ("192x192", "maskable") in icons
        assert ("512x512", "maskable") in icons

        for icon in data["icons"]:
            assert icon["type"] == "image/png"
            rel_path = icon["src"].removeprefix(settings.STATIC_URL)
            assert (STATIC_ROOT_DIR / rel_path).is_file(), f"Missing manifest icon: {icon['src']}"

        assert len(data["shortcuts"]) >= 2

    def test_manifest_authenticated_with_cafe_shortcuts(self):
        cafe = Cafe.objects.create(name="کافه تست", code="testcafe", is_active=True)
        user = User.objects.create_user(
            username="pwa_user",
            password="StrongPassword123!",
            role="requester",
            cafe=cafe,
        )
        client = Client()
        client.force_login(user)

        response = client.get("/manifest.webmanifest")
        assert response.status_code == 200
        data = json.loads(response.content.decode("utf-8"))
        shortcut_urls = [s["url"] for s in data["shortcuts"]]
        assert f"/{cafe.code}/dashboard/" in shortcut_urls
        assert f"/{cafe.code}/purchase-request/" in shortcut_urls

    def test_manifest_disallows_post(self):
        client = Client()
        response = client.post("/manifest.webmanifest")
        assert response.status_code == 405


@pytest.mark.django_db
class TestServiceWorker:
    def test_sw_headers_and_security_rules(self):
        client = Client()
        response = client.get("/sw.js")

        assert response.status_code == 200
        assert "application/javascript" in response["Content-Type"]
        assert response["Service-Worker-Allowed"] == "/"

        cache_control = response["Cache-Control"].lower()
        assert "no-cache" in cache_control
        assert "no-store" in cache_control
        assert "must-revalidate" in cache_control

        body = response.content.decode("utf-8")
        assert "CLEAR_DYNAMIC_CACHE" in body
        assert "SKIP_WAITING" in body
        assert "/offline/" in body
        assert "request.method !== 'GET'" in body
        assert "request.mode === 'navigate'" in body
        assert "/static/" in body

    def test_sw_precache_static_assets_exist_on_disk(self):
        client = Client()
        response = client.get("/sw.js")
        assert response.status_code == 200
        body = response.content.decode("utf-8")

        match = re.search(r"const PRECACHE_URLS = (\[.*?\]);", body, re.DOTALL)
        assert match is not None, "PRECACHE_URLS array not found in /sw.js"

        precache_urls = json.loads(match.group(1))
        assert "/offline/" in precache_urls
        static_urls = [u for u in precache_urls if u.startswith(settings.STATIC_URL)]
        assert len(static_urls) >= 10

        for url in static_urls:
            rel_path = url.removeprefix(settings.STATIC_URL)
            assert (STATIC_ROOT_DIR / rel_path).is_file(), f"Precache asset missing on disk: {url}"

    def test_sw_disallows_post(self):
        client = Client()
        response = client.post("/sw.js")
        assert response.status_code == 405


@pytest.mark.django_db
class TestOfflinePage:
    def test_offline_page_renders_without_login(self):
        client = Client()
        response = client.get("/offline/")

        assert response.status_code == 200
        html = response.content.decode("utf-8")
        assert 'lang="fa"' in html
        assert 'dir="rtl"' in html
        assert "اتصال اینترنت برقرار نیست" in html
        assert "تلاش مجدد" in html
        assert "window.location.reload()" in html
        assert 'href="/manifest.webmanifest"' in html
        assert 'content="#8B5CF6"' in html
        assert "viewport-fit=cover" in html


class TestPWAIconsAndClientScript:
    def test_svg_icon_is_valid(self):
        svg_path = ICONS_DIR / "icon.svg"
        assert svg_path.is_file()
        svg_text = svg_path.read_text(encoding="utf-8")
        root = ET.fromstring(svg_text)
        assert root.tag.endswith("svg")
        assert "#8B5CF6" in svg_text
        assert "#7C3AED" in svg_text

    @pytest.mark.parametrize(
        "filename,expected_size,expect_opaque",
        [
            ("icon-192.png", (192, 192), False),
            ("icon-512.png", (512, 512), False),
            ("icon-maskable-192.png", (192, 192), True),
            ("icon-maskable-512.png", (512, 512), True),
            ("apple-touch-icon.png", (180, 180), True),
            ("favicon-32.png", (32, 32), False),
        ],
    )
    def test_png_icons_dimensions_and_mode(self, filename, expected_size, expect_opaque):
        icon_path = ICONS_DIR / filename
        assert icon_path.is_file(), f"Missing icon file: {icon_path}"
        with Image.open(icon_path) as img:
            assert img.format == "PNG"
            assert img.size == expected_size
            if expect_opaque:
                assert img.mode == "RGB"

    def test_pwa_js_contracts_present(self):
        pwa_js = STATIC_ROOT_DIR / "js" / "pwa.js"
        assert pwa_js.is_file()
        js = pwa_js.read_text(encoding="utf-8")
        assert "serviceWorker.register('/sw.js'" in js
        assert "beforeinstallprompt" in js
        assert "isMobilePhone" in js
        assert "data-pwa-install-btn" in js
        assert "data-pwa-clear-cache" in js
        assert "CLEAR_DYNAMIC_CACHE" in js
        assert "SKIP_WAITING" in js
        assert "Add to Home Screen" in js
        assert "نسخه جدید آماده است" in js


@pytest.mark.django_db
class TestStandaloneTemplatesPWAHead:
    STANDALONE_TEMPLATES = [
        "login.html",
        "select_cafe.html",
        "activity_log.html",
        "analytics_bubble.html",
        "purchases_dashboard.html",
    ]

    @pytest.mark.parametrize("template_name", STANDALONE_TEMPLATES)
    def test_standalone_template_source_includes_pwa_head_and_js(self, template_name):
        content = (TEMPLATES_DIR / template_name).read_text(encoding="utf-8")
        assert "{% include 'includes/pwa_head.html' %}" in content
        assert "js/pwa.js" in content
        assert '<meta name="viewport"' not in content

    def test_login_page_renders_pwa_tags(self):
        client = Client()
        response = client.get("/login/")
        assert response.status_code == 200
        html = response.content.decode("utf-8")
        assert 'href="/manifest.webmanifest"' in html
        assert 'content="#8B5CF6"' in html
        assert "viewport-fit=cover" in html
        assert "apple-touch-icon.png" in html
        assert "js/pwa.js" in html
        assert html.count('name="viewport"') == 1

    def test_select_cafe_page_renders_pwa_tags(self):
        Cafe.objects.create(name="کافه الف", code="alpha", is_active=True)
        manager = User.objects.create_user(
            username="pwa_mgr",
            password="StrongPassword123!",
            role="manager",
            cafe=None,
        )
        client = Client()
        client.force_login(manager)
        response = client.get("/select-cafe/")
        assert response.status_code == 200
        html = response.content.decode("utf-8")
        assert 'href="/manifest.webmanifest"' in html
        assert "viewport-fit=cover" in html
        assert "js/pwa.js" in html
        assert html.count('name="viewport"') == 1

    @pytest.mark.parametrize(
        "template_name,extra_ctx",
        [
            ("activity_log.html", {"cafe_code": "demo", "activities": []}),
            ("analytics_bubble.html", {"cafe_code": "demo", "categories": [], "suppliers": []}),
            ("purchases_dashboard.html", {"cafe_code": "demo", "department_stats": []}),
        ],
    )
    def test_remaining_standalone_templates_render_pwa_tags(self, template_name, extra_ctx):
        user = User.objects.create_user(
            username=f"tpl_{template_name.split('.')[0]}",
            password="StrongPassword123!",
            role="admin",
        )
        ctx = {"user": user, **extra_ctx}
        html = render_to_string(template_name, ctx)
        assert 'href="/manifest.webmanifest"' in html
        assert 'content="#8B5CF6"' in html
        assert "viewport-fit=cover" in html
        assert "js/pwa.js" in html
        assert html.count('name="viewport"') == 1
