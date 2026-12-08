from pathlib import Path
import pytest
from django.template.loader import render_to_string


REPO_ROOT = Path(__file__).resolve().parents[3]
TEMPLATES_DIR = REPO_ROOT / "syntel" / "frontend" / "templates"
STATIC_DIR = REPO_ROOT / "syntel" / "frontend" / "static"


def test_pwa_head_includes_anti_fouc_theme_bootstrap():
    html = render_to_string("includes/pwa_head.html")
    assert "kuker_theme" in html
    assert "data-theme" in html
    assert "data-bs-theme" in html
    assert "#0B1120" in html
    assert "try" in html and "catch" in html


def test_theme_js_exposes_kuker_theme_api_and_guards():
    js_path = STATIC_DIR / "js" / "theme.js"
    assert js_path.exists(), "syntel/frontend/static/js/theme.js must exist"
    content = js_path.read_text(encoding="utf-8")
    for token in (
        "window.KukerTheme",
        "kuker_theme",
        "data-theme-toggle",
        "kuker:themechange",
        "aria-pressed",
        "syncCharts",
        "typeof Chart",
    ):
        assert token in content, f"Missing expected token in theme.js: {token}"
