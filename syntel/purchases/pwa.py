"""PWA views: Web App Manifest, Service Worker, and Offline fallback page."""

import json

from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.templatetags.static import static
from django.views.decorators.http import require_http_methods

SW_CACHE_VERSION = "20261203v1"


def _get_authenticated_cafe_code(request) -> str | None:
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        return None
    cafe = getattr(request, "cafe", None)
    if cafe and getattr(cafe, "code", None):
        return cafe.code
    session = getattr(request, "session", None)
    if session:
        selected = session.get("selected_cafe_code")
        if selected:
            return selected
    user_cafe = getattr(user, "cafe", None)
    if user_cafe and getattr(user_cafe, "code", None):
        return user_cafe.code
    return None


@require_http_methods(["GET", "HEAD"])
def manifest_view(request) -> JsonResponse:
    """Serve /manifest.webmanifest with application/manifest+json."""
    icon_192 = static("pwa/icons/icon-192.png") + "?v=20261203"
    icon_512 = static("pwa/icons/icon-512.png") + "?v=20261203"
    maskable_192 = static("pwa/icons/icon-maskable-192.png") + "?v=20261203"
    maskable_512 = static("pwa/icons/icon-maskable-512.png") + "?v=20261203"

    cafe_code = _get_authenticated_cafe_code(request)
    if cafe_code:
        shortcuts = [
            {
                "name": "داشبورد",
                "short_name": "داشبورد",
                "description": "مشاهده داشبورد کافه فعال",
                "url": f"/{cafe_code}/dashboard/",
                "icons": [{"src": icon_192, "sizes": "192x192", "type": "image/png"}],
            },
            {
                "name": "ثبت درخواست کالا",
                "short_name": "ثبت درخواست",
                "description": "ثبت سریع درخواست جدید خرید",
                "url": f"/{cafe_code}/purchase-request/",
                "icons": [{"src": icon_192, "sizes": "192x192", "type": "image/png"}],
            },
        ]
    else:
        shortcuts = [
            {
                "name": "داشبورد",
                "short_name": "داشبورد",
                "description": "ورود به سامانه Kuker",
                "url": "/?source=pwa",
                "icons": [{"src": icon_192, "sizes": "192x192", "type": "image/png"}],
            },
            {
                "name": "انتخاب کافه",
                "short_name": "انتخاب کافه",
                "description": "انتخاب شعبه کافه یا رستوران",
                "url": "/select-cafe/",
                "icons": [{"src": icon_192, "sizes": "192x192", "type": "image/png"}],
            },
        ]

    payload = {
        "id": "/?source=pwa",
        "name": "Kuker — مدیریت خرید و انبار",
        "short_name": "Kuker",
        "description": "سامانه مدیریت خرید، انبار و مالی کافه‌ها و رستوران‌های Kuker",
        "dir": "rtl",
        "lang": "fa",
        "display": "standalone",
        "display_override": ["standalone", "minimal-ui"],
        "orientation": "portrait-primary",
        "theme_color": "#7C3AED",
        "background_color": "#F4F6FB",
        "start_url": "/?source=pwa",
        "scope": "/",
        "icons": [
            {
                "src": icon_192,
                "sizes": "192x192",
                "type": "image/png",
                "purpose": "any",
            },
            {
                "src": icon_512,
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "any",
            },
            {
                "src": maskable_192,
                "sizes": "192x192",
                "type": "image/png",
                "purpose": "maskable",
            },
            {
                "src": maskable_512,
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "maskable",
            },
        ],
        "shortcuts": shortcuts,
    }

    response = JsonResponse(
        payload,
        content_type="application/manifest+json; charset=utf-8",
        json_dumps_params={"ensure_ascii": False},
    )
    response["Cache-Control"] = "private, no-cache"
    return response


@require_http_methods(["GET", "HEAD"])
def service_worker_view(request) -> HttpResponse:
    """Serve /sw.js from root scope with strict no-cache and security rules."""
    precache_urls = [
        "/offline/",
        static("pwa/icons/icon.svg"),
        static("pwa/icons/icon-192.png"),
        static("pwa/icons/icon-512.png"),
        static("pwa/icons/icon-maskable-192.png"),
        static("pwa/icons/icon-maskable-512.png"),
        static("pwa/icons/apple-touch-icon.png"),
        static("pwa/icons/favicon-32.png"),
        static("fonts/vazir-font.css"),
        static("fonts/vazir/Vazir-Regular.woff2"),
        static("fonts/vazir/Vazir-Bold.woff2"),
        static("fonts/vazir/Vazir-Medium.woff2"),
        static("fonts/brand/PlusJakartaSans-ExtraBold.woff2"),
        static("css/dashboard_layout.css"),
        static("css/ui_system.css"),
        static("js/dashboard_layout.js"),
        static("js/pwa.js"),
        static("vendor/fontawesome/css/all.min.css"),
        static("vendor/fontawesome/webfonts/fa-solid-900.woff2"),
        static("vendor/bootstrap/bootstrap.min.css"),
        static("vendor/bootstrap/bootstrap.bundle.min.js"),
        static("vendor/htmx/htmx.min.js"),
    ]

    precache_json = json.dumps(precache_urls, ensure_ascii=False)

    sw_script = f"""/* Kuker Service Worker — {SW_CACHE_VERSION} */
'use strict';

const CACHE_VERSION = '{SW_CACHE_VERSION}';
const STATIC_CACHE = 'kuker-static-' + CACHE_VERSION;
const DYNAMIC_CACHE = 'kuker-dynamic-' + CACHE_VERSION;
const OFFLINE_URL = '/offline/';
const PRECACHE_URLS = {precache_json};

const SENSITIVE_PATH_PREFIXES = [
    '/api/',
    '/media/',
    '/admin/',
    '/login/',
    '/logout/',
    '/select-cafe/',
    '/health/',
    '/backup/',
    '/accounts/',
    '/swagger/',
    '/redoc/'
];

function isSensitivePath(pathname) {{
    if (pathname === '/sw.js') return true;
    for (let i = 0; i < SENSITIVE_PATH_PREFIXES.length; i += 1) {{
        if (pathname.indexOf(SENSITIVE_PATH_PREFIXES[i]) === 0) {{
            return true;
        }}
    }}
    return pathname.indexOf('/api/') !== -1;
}}

function isCacheableStaticResponse(response) {{
    return Boolean(
        response &&
        response.ok &&
        response.status === 200 &&
        (response.type === 'basic' || response.type === 'default')
    );
}}

self.addEventListener('install', (event) => {{
    event.waitUntil(
        caches.open(STATIC_CACHE).then((cache) =>
            Promise.allSettled(
                PRECACHE_URLS.map((url) =>
                    fetch(new Request(url, {{ cache: 'reload' }}))
                        .then((response) => {{
                            if (isCacheableStaticResponse(response)) {{
                                return cache.put(url, response);
                            }}
                            return null;
                        }})
                        .catch(() => null)
                )
            )
        )
    );
}});

self.addEventListener('activate', (event) => {{
    event.waitUntil(
        caches.keys()
            .then((keys) =>
                Promise.all(
                    keys
                        .filter((key) => key !== STATIC_CACHE && key !== DYNAMIC_CACHE)
                        .map((key) => caches.delete(key))
                )
            )
            .then(() => self.clients.claim())
    );
}});

self.addEventListener('message', (event) => {{
    const data = event.data;
    if (!data || typeof data !== 'object') return;

    if (data.type === 'SKIP_WAITING') {{
        self.skipWaiting();
        return;
    }}

    if (data.type === 'CLEAR_DYNAMIC_CACHE') {{
        event.waitUntil(
            caches.keys()
                .then((keys) =>
                    Promise.all(
                        keys
                            .filter((key) => key !== STATIC_CACHE)
                            .map((key) => caches.delete(key))
                    )
                )
                .then(() => {{
                    if (event.ports && event.ports[0]) {{
                        event.ports[0].postMessage({{ cleared: true }});
                    }}
                }})
        );
    }}
}});

self.addEventListener('fetch', (event) => {{
    const request = event.request;

    // Never intercept or cache mutating / non-GET requests (POST, PUT, DELETE, PATCH, etc.).
    if (request.method !== 'GET') {{
        return;
    }}

    let url;
    try {{
        url = new URL(request.url);
    }} catch (err) {{
        return;
    }}

    // Only handle same-origin requests.
    if (url.origin !== self.location.origin) {{
        return;
    }}

    // Never cache sw.js itself.
    if (url.pathname === '/sw.js') {{
        return;
    }}

    // Cache-First for /static/ assets (only 200 OK basic responses).
    if (url.pathname.indexOf('/static/') === 0) {{
        event.respondWith(
            caches.match(request).then((cached) => {{
                if (cached) {{
                    return cached;
                }}
                return fetch(request).then((networkResponse) => {{
                    if (isCacheableStaticResponse(networkResponse)) {{
                        const copy = networkResponse.clone();
                        caches.open(STATIC_CACHE).then((cache) => cache.put(request, copy));
                    }}
                    return networkResponse;
                }});
            }})
        );
        return;
    }}

    // Offline fallback page: Network-First with static cache fallback.
    if (url.pathname === OFFLINE_URL) {{
        event.respondWith(
            fetch(request)
                .then((response) => {{
                    if (isCacheableStaticResponse(response)) {{
                        const copy = response.clone();
                        caches.open(STATIC_CACHE).then((cache) => cache.put(OFFLINE_URL, copy));
                    }}
                    return response;
                }})
                .catch(() => caches.match(OFFLINE_URL))
        );
        return;
    }}

    // Sensitive API, JSON, auth, media, and admin endpoints are never cached.
    if (isSensitivePath(url.pathname) && request.mode !== 'navigate') {{
        return;
    }}

    // Network-First for HTML navigations with /offline/ fallback on network failure.
    // Authenticated / dynamic HTML pages are intentionally NOT stored in cache
    // so multi-tenant and post-logout data is never leaked across sessions.
    if (request.mode === 'navigate') {{
        event.respondWith(
            fetch(request).catch(() =>
                caches.match(OFFLINE_URL).then(
                    (offlineRes) =>
                        offlineRes ||
                        new Response(
                            '<!DOCTYPE html><html lang="fa" dir="rtl"><meta charset="UTF-8"><body style="font-family:sans-serif;text-align:center;padding:2rem;">اتصال اینترنت برقرار نیست</body></html>',
                            {{ status: 503, headers: {{ 'Content-Type': 'text/html; charset=utf-8' }} }}
                        )
                )
            )
        );
    }}
}});
"""

    response = HttpResponse(
        sw_script,
        content_type="application/javascript; charset=utf-8",
    )
    response["Service-Worker-Allowed"] = "/"
    response["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response["Pragma"] = "no-cache"
    return response


@require_http_methods(["GET", "HEAD"])
def offline_view(request) -> HttpResponse:
    """Render standalone RTL offline fallback page without requiring authentication."""
    return render(request, "offline.html", status=200)
