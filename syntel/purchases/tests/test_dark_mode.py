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


def test_dark_mode_css_defines_spec_tokens_and_third_party_skins():
    css_path = STATIC_DIR / "css" / "dark_mode.css"
    assert css_path.exists(), "syntel/frontend/static/css/dark_mode.css must exist"
    css = css_path.read_text(encoding="utf-8")
    for token in (
        'html[data-theme="dark"]',
        "--bg-page: #0B1120",
        "--bg-sidebar: #0F172A",
        "--bg-card: #131D31",
        "--text-primary: #F1F5F9",
        "color-scheme: dark",
        ".select2-container",
        ".datepicker-plot-area",
        ".products-page",
        ".users-page",
        ".ui-table-scroll",
        ".ui-btn-success",
        ".cogs-chip.is-cost",
        ".nav-section-title",
    ):
        assert token in css, f"Missing expected token in dark_mode.css: {token}"


def test_dashboard_layout_wires_dark_mode_assets_toggles_and_svg():
    tpl = (TEMPLATES_DIR / "dashboard_layout.html").read_text(encoding="utf-8")
    assert "css/dark_mode.css" in tpl
    assert "js/theme.js" in tpl
    assert tpl.index("css/dark_mode.css") > tpl.index("block extra_css"), (
        "dark_mode.css must load AFTER {% block extra_css %} so page stylesheets cannot override dark tokens"
    )
    assert tpl.count("data-theme-toggle") >= 3
    assert 'fill="#0F172A"' not in tpl
    assert 'stroke="#0F172A"' not in tpl


def test_kuker_splash_supports_dark_theme_and_currentcolor_svg():
    tpl = (TEMPLATES_DIR / "includes" / "kuker_splash.html").read_text(encoding="utf-8")
    assert 'data-theme="dark"' in tpl
    assert 'fill="#0F172A"' not in tpl
    assert 'stroke="#0F172A"' not in tpl


def test_project_css_files_have_no_bare_light_surface_backgrounds():
    import re
    css_dir = STATIC_DIR / "css"
    bare_light_bg = re.compile(
        r"background(?:-color)?\s*:\s*(?:#fff(?:fff)?|#f8fafc|#f1f5f9|#fafafa|#f4f6fb|white)\s*(?:!important)?\s*;",
        re.IGNORECASE,
    )
    offenders = {}
    for css_file in sorted(css_dir.glob("*.css")):
        if css_file.name == "dark_mode.css":
            continue
        lines = css_file.read_text(encoding="utf-8").splitlines()
        in_root = False
        hits = []
        for idx, line in enumerate(lines, start=1):
            stripped = line.strip()
            if stripped.startswith(":root"):
                in_root = True
            if in_root and "}" in stripped:
                in_root = False
                continue
            if not in_root and bare_light_bg.search(line):
                hits.append(f"L{idx}: {stripped}")
        if hits:
            offenders[css_file.name] = hits
    assert not offenders, f"Found bare light surface backgrounds in CSS files: {offenders}"


@pytest.mark.parametrize("template_name", ["login.html", "select_cafe.html", "offline.html"])
def test_standalone_pages_support_dark_mode_and_toggle(template_name):
    content = (TEMPLATES_DIR / template_name).read_text(encoding="utf-8")
    assert "dark_mode.css" in content or 'data-theme="dark"' in content
    assert "js/theme.js" in content
    assert "data-theme-toggle" in content
    assert 'fill="#0F172A"' not in content
    assert 'stroke="#0F172A"' not in content


@pytest.mark.django_db
def test_login_view_renders_dark_mode_assets_and_anti_fouc(client):
    resp = client.get("/login/")
    assert resp.status_code == 200
    body = resp.content.decode("utf-8")
    assert "kuker_theme" in body
    assert "css/dark_mode.css" in body
    assert "js/theme.js" in body
    assert "data-theme-toggle" in body
