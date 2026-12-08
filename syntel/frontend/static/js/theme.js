/**
 * Kuker (Syntel) — Theme Controller (`theme.js`)
 * Strictly 2-state Light / Dark mode backed by localStorage['kuker_theme'].
 * Synchronizes data-theme, Bootstrap 5.3 data-bs-theme, meta[name="theme-color"],
 * all [data-theme-toggle] controls, and active Chart.js instances.
 */
(function () {
    'use strict';

    var STORAGE_KEY = 'kuker_theme';
    var LIGHT_THEME_COLOR = '#7C3AED';
    var DARK_THEME_COLOR = '#0B1120';

    function normalize(value) {
        return value === 'dark' ? 'dark' : 'light';
    }

    function readStoredTheme() {
        try {
            return normalize(window.localStorage.getItem(STORAGE_KEY));
        } catch (err) {
            return 'light';
        }
    }

    function persistTheme(mode) {
        try {
            window.localStorage.setItem(STORAGE_KEY, mode);
        } catch (err) {
            // Private browsing or storage disabled — degrade gracefully.
        }
    }

    function getCurrentTheme() {
        var attr = document.documentElement.getAttribute('data-theme');
        if (attr === 'dark' || attr === 'light') {
            return attr;
        }
        return readStoredTheme();
    }

    function updateMetaThemeColor(mode) {
        var meta = document.querySelector('meta[name="theme-color"]');
        if (meta) {
            meta.setAttribute('content', mode === 'dark' ? DARK_THEME_COLOR : LIGHT_THEME_COLOR);
        }
    }

    function syncToggleButtons(mode) {
        var isDark = mode === 'dark';
        var nextLabel = isDark ? 'حالت روشن' : 'حالت تاریک';
        var buttons = document.querySelectorAll('[data-theme-toggle]');

        for (var i = 0; i < buttons.length; i++) {
            var btn = buttons[i];
            btn.setAttribute('aria-pressed', isDark ? 'true' : 'false');
            btn.setAttribute('title', nextLabel);
            btn.setAttribute('aria-label', nextLabel);

            var icon = btn.querySelector('[data-theme-icon]');
            if (icon) {
                icon.classList.remove('fa-moon', 'fa-sun');
                icon.classList.add(isDark ? 'fa-sun' : 'fa-moon');
            }

            var label = btn.querySelector('[data-theme-label]');
            if (label) {
                label.textContent = nextLabel;
            }
        }
    }

    function syncCharts(mode) {
        if (typeof Chart === 'undefined') {
            return;
        }
        var current = normalize(mode || getCurrentTheme());
        var isDark = current === 'dark';
        var textColor = isDark ? '#CBD5E1' : '#475569';
        var gridColor = isDark ? 'rgba(148, 163, 184, 0.14)' : 'rgba(148, 163, 184, 0.22)';
        var tooltipBg = isDark ? '#0F172A' : '#1E293B';
        var tooltipBorder = isDark ? '#334155' : 'transparent';

        try {
            if (Chart.defaults) {
                Chart.defaults.color = textColor;
                Chart.defaults.borderColor = gridColor;
                if (Chart.defaults.plugins && Chart.defaults.plugins.tooltip) {
                    Chart.defaults.plugins.tooltip.backgroundColor = tooltipBg;
                    Chart.defaults.plugins.tooltip.titleColor = '#F8FAFC';
                    Chart.defaults.plugins.tooltip.bodyColor = '#E2E8F0';
                    Chart.defaults.plugins.tooltip.borderColor = tooltipBorder;
                    Chart.defaults.plugins.tooltip.borderWidth = isDark ? 1 : 0;
                }
            }

            var instances = Chart.instances ? Object.values(Chart.instances) : [];
            for (var i = 0; i < instances.length; i++) {
                var chart = instances[i];
                if (!chart || !chart.options) continue;

                if (chart.options.scales) {
                    var scaleKeys = Object.keys(chart.options.scales);
                    for (var k = 0; k < scaleKeys.length; k++) {
                        var scale = chart.options.scales[scaleKeys[k]];
                        if (!scale) continue;
                        if (scale.ticks) scale.ticks.color = textColor;
                        if (scale.grid) scale.grid.color = gridColor;
                        if (scale.title) scale.title.color = textColor;
                    }
                }
                if (chart.options.plugins && chart.options.plugins.legend && chart.options.plugins.legend.labels) {
                    chart.options.plugins.legend.labels.color = textColor;
                }
                if (chart.options.plugins && chart.options.plugins.title) {
                    chart.options.plugins.title.color = isDark ? '#F1F5F9' : '#0F172A';
                }
                if (typeof chart.update === 'function') {
                    chart.update('none');
                }
            }
        } catch (err) {
            // Never break page interaction if a custom Chart instance has unusual config.
        }
    }

    function applyTheme(mode, options) {
        var opts = options || {};
        var normalized = normalize(mode);
        var root = document.documentElement;

        root.setAttribute('data-theme', normalized);
        root.setAttribute('data-bs-theme', normalized);
        updateMetaThemeColor(normalized);

        if (opts.persist !== false) {
            persistTheme(normalized);
        }

        syncToggleButtons(normalized);
        syncCharts(normalized);

        if (opts.emit !== false) {
            try {
                window.dispatchEvent(new CustomEvent('kuker:themechange', {
                    detail: { theme: normalized }
                }));
            } catch (err) {
                // Ignore CustomEvent issues on legacy browsers.
            }
        }

        return normalized;
    }

    function toggleTheme() {
        var next = getCurrentTheme() === 'dark' ? 'light' : 'dark';
        return applyTheme(next, { persist: true, emit: true });
    }

    window.KukerTheme = {
        get: getCurrentTheme,
        set: function (mode) {
            return applyTheme(mode, { persist: true, emit: true });
        },
        toggle: toggleTheme,
        syncCharts: function () {
            syncCharts(getCurrentTheme());
        }
    };

    document.addEventListener('click', function (event) {
        var target = event.target && event.target.closest
            ? event.target.closest('[data-theme-toggle]')
            : null;
        if (!target) return;
        event.preventDefault();
        toggleTheme();
    });

    function init() {
        var current = getCurrentTheme();
        applyTheme(current, { persist: false, emit: false });
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }

    // Re-sync Chart.js after deferred/inline page scripts initialize charts on load.
    window.addEventListener('load', function () {
        syncCharts(getCurrentTheme());
    });
})();
