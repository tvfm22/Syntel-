/* ==========================================================================
   Kuker (Syntel) — Mobile UI Core Controller (`mobile_ui.js`)
   Provides:
     1. Top Navigation & HTMX Loading Progress Bar (.ui-top-progress)
     2. Filter Bottom Sheet Manager ([data-sheet-open], [data-sheet-close])
     3. Delegated Touch Quantity Stepper (.ui-stepper, .ui-stepper-btn, .ui-stepper-input)
     4. Legacy .ui-table Responsive Scroll Wrapper (.ui-table-wrap)
     5. Bottom Nav Body State Detection (has-bottom-nav)
   ========================================================================== */
(function () {
    'use strict';

    if (window.__kukerMobileUIInit) return;
    window.__kukerMobileUIInit = true;

    var MOBILE_BP = '(max-width: 767.98px)';

    function toAsciiDigits(value) {
        if (value === null || value === undefined) return '';
        return String(value)
            .replace(/[۰-۹]/g, function (d) { return String(d.charCodeAt(0) - 0x06F0); })
            .replace(/[٠-٩]/g, function (d) { return String(d.charCodeAt(0) - 0x0660); })
            .replace(/٫/g, '.');
    }

    /* ── 1. Top Loading Progress Bar (.ui-top-progress) ── */
    var progressBarEl = null;
    var progressFillEl = null;
    var progressTimer = null;
    var progressHideTimer = null;
    var progressVal = 0;

    function ensureProgressBar() {
        if (progressBarEl && document.body && document.body.contains(progressBarEl)) {
            return progressBarEl;
        }
        progressBarEl = document.querySelector('.ui-top-progress');
        if (!progressBarEl && document.body) {
            progressBarEl = document.createElement('div');
            progressBarEl.className = 'ui-top-progress';
            progressBarEl.setAttribute('aria-hidden', 'true');
            progressBarEl.innerHTML = '<div class="ui-top-progress-bar"></div>';
            document.body.appendChild(progressBarEl);
        }
        if (progressBarEl) {
            progressFillEl = progressBarEl.querySelector('.ui-top-progress-bar');
        }
        return progressBarEl;
    }

    function setProgressWidth(pct) {
        progressVal = pct;
        if (progressFillEl) {
            progressFillEl.style.width = pct + '%';
        }
    }

    function startProgress() {
        if (!ensureProgressBar() || !progressFillEl) return;
        clearInterval(progressTimer);
        clearTimeout(progressHideTimer);
        progressBarEl.classList.add('is-active');
        setProgressWidth(14);
        progressTimer = setInterval(function () {
            if (progressVal < 85) {
                var step = Math.max(1.5, (85 - progressVal) * 0.16);
                setProgressWidth(Math.min(85, Math.round((progressVal + step) * 10) / 10));
            }
        }, 180);
    }

    function doneProgress() {
        if (!progressBarEl || !progressFillEl) return;
        clearInterval(progressTimer);
        clearTimeout(progressHideTimer);
        setProgressWidth(100);
        progressHideTimer = setTimeout(function () {
            if (progressBarEl) progressBarEl.classList.remove('is-active');
            setTimeout(function () {
                if (progressBarEl && !progressBarEl.classList.contains('is-active')) {
                    setProgressWidth(0);
                }
            }, 220);
        }, 160);
    }

    function resetProgress() {
        clearInterval(progressTimer);
        clearTimeout(progressHideTimer);
        if (progressBarEl) progressBarEl.classList.remove('is-active');
        setProgressWidth(0);
    }

    document.addEventListener('htmx:beforeRequest', startProgress);
    document.addEventListener('htmx:afterRequest', doneProgress);
    document.addEventListener('htmx:responseError', doneProgress);
    document.addEventListener('htmx:sendError', doneProgress);
    document.addEventListener('htmx:timeout', doneProgress);
    document.addEventListener('htmx:abort', doneProgress);

    document.addEventListener('submit', function (e) {
        var form = e.target;
        if (!form || !form.tagName || form.tagName.toLowerCase() !== 'form') return;
        if (form.hasAttribute('data-no-progress')) return;
        if ((form.getAttribute('target') || '').toLowerCase() === '_blank') return;
        if (form.hasAttribute('hx-get') || form.hasAttribute('hx-post') ||
            form.hasAttribute('hx-put') || form.hasAttribute('hx-delete')) {
            return;
        }
        setTimeout(function () {
            if (!e.defaultPrevented) {
                startProgress();
            }
        }, 0);
    });

    document.addEventListener('click', function (e) {
        if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
        var link = e.target && e.target.closest ? e.target.closest('a[href]') : null;
        if (!link) return;
        if (link.hasAttribute('download') || link.hasAttribute('data-no-progress') ||
            link.hasAttribute('data-sheet-open') || link.hasAttribute('data-sheet-close') ||
            link.hasAttribute('hx-get') || link.hasAttribute('hx-post')) {
            return;
        }
        if ((link.getAttribute('target') || '').toLowerCase() === '_blank') return;

        var rawHref = (link.getAttribute('href') || '').trim();
        if (!rawHref || rawHref.charAt(0) === '#' ||
            rawHref.indexOf('javascript:') === 0 ||
            rawHref.indexOf('mailto:') === 0 ||
            rawHref.indexOf('tel:') === 0) {
            return;
        }

        try {
            var targetUrl = new URL(link.href, window.location.href);
            if (targetUrl.origin !== window.location.origin) return;
            if (targetUrl.pathname === window.location.pathname &&
                targetUrl.search === window.location.search &&
                targetUrl.hash) {
                return;
            }
        } catch (err) {
            return;
        }

        setTimeout(function () {
            if (!e.defaultPrevented) {
                startProgress();
            }
        }, 0);
    });

    window.addEventListener('pageshow', resetProgress);

    /* ── 2. Filter Bottom Sheet Manager (.ui-filter-sheet) ── */
    var activeSheet = null;
    var activeTrigger = null;
    var sheetBackdrop = null;

    function isMobileSheetViewport() {
        return window.matchMedia ? window.matchMedia(MOBILE_BP).matches : window.innerWidth < 768;
    }

    function ensureSheetBackdrop() {
        if (sheetBackdrop && document.body && document.body.contains(sheetBackdrop)) {
            return sheetBackdrop;
        }
        sheetBackdrop = document.querySelector('.ui-sheet-backdrop');
        if (!sheetBackdrop && document.body) {
            sheetBackdrop = document.createElement('div');
            sheetBackdrop.className = 'ui-sheet-backdrop';
            sheetBackdrop.setAttribute('aria-hidden', 'true');
            sheetBackdrop.setAttribute('data-sheet-close', '');
            document.body.appendChild(sheetBackdrop);
        }
        return sheetBackdrop;
    }

    function resolveSheet(target) {
        if (!target) return null;
        if (typeof target !== 'string') return target;
        var sel = target.trim();
        if (!sel) return null;
        try {
            var el = document.querySelector(sel);
            if (el) return el;
        } catch (err) {}
        if (sel.charAt(0) !== '#' && sel.charAt(0) !== '.') {
            return document.getElementById(sel);
        }
        return null;
    }

    function openSheet(target, triggerEl) {
        var sheet = resolveSheet(target);
        if (!sheet) return;

        if (!isMobileSheetViewport()) {
            if (typeof sheet.scrollIntoView === 'function') {
                sheet.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
            }
            return;
        }

        if (activeSheet && activeSheet !== sheet) {
            closeSheet(activeSheet, true);
        }

        var backdrop = ensureSheetBackdrop();
        activeSheet = sheet;
        activeTrigger = triggerEl || document.activeElement;

        if (backdrop) {
            backdrop.classList.add('is-open', 'open');
            backdrop.setAttribute('aria-hidden', 'false');
        }

        sheet.style.transform = '';
        sheet.classList.add('is-open', 'open');
        sheet.setAttribute('aria-hidden', 'false');
        if (!sheet.hasAttribute('tabindex')) {
            sheet.setAttribute('tabindex', '-1');
        }
        if (document.body) {
            document.body.classList.add('ui-sheet-open');
        }
        if (triggerEl && triggerEl.setAttribute) {
            triggerEl.setAttribute('aria-expanded', 'true');
        }

        setTimeout(function () {
            if (activeSheet === sheet) {
                var focusTarget = sheet.querySelector('input:not([type="hidden"]), select, button, [tabindex]:not([tabindex="-1"])');
                try {
                    (focusTarget || sheet).focus({ preventScroll: true });
                } catch (err) {}
            }
        }, 60);
    }

    function closeSheet(target, keepBackdrop) {
        var sheet = target ? resolveSheet(target) : activeSheet;
        if (!sheet) return;

        sheet.style.transform = '';
        sheet.style.transition = '';
        sheet.classList.remove('is-open', 'open');
        sheet.setAttribute('aria-hidden', 'true');

        if (!keepBackdrop) {
            if (sheetBackdrop) {
                sheetBackdrop.classList.remove('is-open', 'open');
                sheetBackdrop.setAttribute('aria-hidden', 'true');
            }
            if (document.body) {
                document.body.classList.remove('ui-sheet-open');
            }
        }

        if (activeTrigger && activeTrigger.setAttribute) {
            activeTrigger.setAttribute('aria-expanded', 'false');
            if (!keepBackdrop && typeof activeTrigger.focus === 'function') {
                try {
                    activeTrigger.focus({ preventScroll: true });
                } catch (err) {}
            }
        }

        if (activeSheet === sheet) {
            activeSheet = null;
            if (!keepBackdrop) activeTrigger = null;
        }
    }

    function closeAllSheets() {
        document.querySelectorAll('.ui-filter-sheet.is-open, .ui-filter-sheet.open').forEach(function (s) {
            closeSheet(s, true);
        });
        if (activeSheet) {
            closeSheet(activeSheet, true);
        }
        if (sheetBackdrop) {
            sheetBackdrop.classList.remove('is-open', 'open');
            sheetBackdrop.setAttribute('aria-hidden', 'true');
        }
        if (document.body) {
            document.body.classList.remove('ui-sheet-open');
        }
        if (activeTrigger && activeTrigger.setAttribute) {
            activeTrigger.setAttribute('aria-expanded', 'false');
        }
        activeSheet = null;
        activeTrigger = null;
    }

    document.addEventListener('click', function (e) {
        var openBtn = e.target && e.target.closest ? e.target.closest('[data-sheet-open]') : null;
        if (openBtn) {
            e.preventDefault();
            openSheet(openBtn.getAttribute('data-sheet-open'), openBtn);
            return;
        }

        var closeBtn = e.target && e.target.closest ? e.target.closest('[data-sheet-close]') : null;
        if (closeBtn) {
            var explicitSel = closeBtn.getAttribute('data-sheet-close');
            if (explicitSel) {
                closeSheet(explicitSel);
            } else {
                var parentSheet = closeBtn.closest('.ui-filter-sheet');
                if (parentSheet) {
                    closeSheet(parentSheet);
                } else {
                    closeAllSheets();
                }
            }
        }
    });

    document.addEventListener('keydown', function (e) {
        if (e.key === 'Escape' && activeSheet) {
            closeAllSheets();
            e.preventDefault();
        }
    });

    /* Swipe-down gesture on bottom sheet handle / top area */
    var dragSheet = null;
    var dragStartY = 0;
    var dragCurrentY = 0;
    var isDraggingSheet = false;

    document.addEventListener('touchstart', function (e) {
        if (!activeSheet || !e.touches || e.touches.length !== 1) return;
        var sheet = e.target && e.target.closest ? e.target.closest('.ui-filter-sheet.is-open, .ui-filter-sheet.open') : null;
        if (!sheet) return;

        var touchY = e.touches[0].clientY;
        var rect = sheet.getBoundingClientRect();
        var inHandle = Boolean(e.target.closest('.ui-filter-sheet-handle, .ui-filter-sheet-head'));
        var inTopZone = (touchY - rect.top) <= 52 && sheet.scrollTop <= 0;

        if (inHandle || inTopZone) {
            dragSheet = sheet;
            dragStartY = touchY;
            dragCurrentY = 0;
            isDraggingSheet = true;
            dragSheet.style.transition = 'none';
        }
    }, { passive: true });

    document.addEventListener('touchmove', function (e) {
        if (!isDraggingSheet || !dragSheet || !e.touches || e.touches.length !== 1) return;
        var dy = e.touches[0].clientY - dragStartY;
        if (dy > 0) {
            dragCurrentY = dy;
            dragSheet.style.transform = 'translateY(' + dy + 'px)';
        } else {
            dragCurrentY = 0;
            dragSheet.style.transform = 'translateY(0px)';
        }
    }, { passive: true });

    function endSheetDrag() {
        if (!isDraggingSheet || !dragSheet) return;
        var sheet = dragSheet;
        var dy = dragCurrentY;
        isDraggingSheet = false;
        dragSheet = null;
        dragCurrentY = 0;

        sheet.style.transition = '';
        sheet.style.transform = '';
        if (dy > 64) {
            closeSheet(sheet);
        }
    }

    document.addEventListener('touchend', endSheetDrag, { passive: true });
    document.addEventListener('touchcancel', endSheetDrag, { passive: true });

    var sheetResizeTimer = null;
    window.addEventListener('resize', function () {
        clearTimeout(sheetResizeTimer);
        sheetResizeTimer = setTimeout(function () {
            if (!isMobileSheetViewport() && activeSheet) {
                closeAllSheets();
            }
        }, 120);
    });

    /* ── 3. Delegated Touch Quantity Stepper (.ui-stepper) ── */
    function countDecimals(numStr) {
        var s = toAsciiDigits(numStr).trim();
        var idx = s.indexOf('.');
        return idx === -1 ? 0 : s.length - idx - 1;
    }

    function getStepDirection(btn) {
        var ds = (btn.getAttribute('data-step') || btn.getAttribute('data-action') || '').trim().toLowerCase();
        if (ds === 'up' || ds === 'inc' || ds === 'plus' || ds === '+' || ds === '1') return 1;
        if (ds === 'down' || ds === 'dec' || ds === 'minus' || ds === '-' || ds === '-1') return -1;

        if (btn.classList.contains('is-inc') || btn.classList.contains('ui-stepper-inc') || btn.classList.contains('is-plus')) return 1;
        if (btn.classList.contains('is-dec') || btn.classList.contains('ui-stepper-dec') || btn.classList.contains('is-minus')) return -1;

        if (btn.querySelector('.fa-plus, .fa-circle-plus, .fa-square-plus')) return 1;
        if (btn.querySelector('.fa-minus, .fa-circle-minus, .fa-square-minus')) return -1;

        var txt = (btn.textContent || '').trim();
        if (txt === '+' || txt === '＋') return 1;
        if (txt === '-' || txt === '−' || txt === '–') return -1;
        return 0;
    }

    document.addEventListener('click', function (e) {
        var btn = e.target && e.target.closest ? e.target.closest('.ui-stepper-btn') : null;
        if (!btn) return;
        e.preventDefault();

        if (btn.disabled || btn.getAttribute('aria-disabled') === 'true') return;
        var stepper = btn.closest('.ui-stepper');
        if (!stepper) return;

        var input = stepper.querySelector('.ui-stepper-input') || stepper.querySelector('input');
        if (!input || input.disabled || input.readOnly) return;

        var dir = getStepDirection(btn);
        if (!dir) return;

        var stepAttr = toAsciiDigits(btn.getAttribute('data-step-size') || input.getAttribute('step') || '1').trim();
        var stepVal = (stepAttr === '' || stepAttr.toLowerCase() === 'any') ? 1 : parseFloat(stepAttr);
        if (!isFinite(stepVal) || stepVal <= 0) stepVal = 1;

        var minAttr = toAsciiDigits(input.getAttribute('min')).trim();
        var maxAttr = toAsciiDigits(input.getAttribute('max')).trim();
        var hasMin = minAttr !== '' && isFinite(parseFloat(minAttr));
        var hasMax = maxAttr !== '' && isFinite(parseFloat(maxAttr));
        var minVal = hasMin ? parseFloat(minAttr) : -Infinity;
        var maxVal = hasMax ? parseFloat(maxAttr) : Infinity;

        var rawCur = toAsciiDigits(input.value).trim();
        var nextVal;
        if (rawCur === '' || !isFinite(parseFloat(rawCur))) {
            var base = hasMin && minVal > 0 ? minVal : 0;
            nextVal = dir > 0 ? (hasMin && minVal > 0 ? minVal : base + stepVal) : (hasMin ? minVal : 0);
        } else {
            nextVal = parseFloat(rawCur) + (dir * stepVal);
        }

        if (hasMin && nextVal < minVal) nextVal = minVal;
        if (hasMax && nextVal > maxVal) nextVal = maxVal;

        var precision = Math.min(6, Math.max(
            countDecimals(rawCur),
            countDecimals(String(stepVal)),
            hasMin ? countDecimals(minAttr) : 0
        ));
        var rounded = precision > 0 ? Number(nextVal.toFixed(precision)) : Math.round(nextVal);
        var formatted = String(rounded);

        if (input.value !== formatted) {
            input.value = formatted;
            input.dispatchEvent(new Event('input', { bubbles: true }));
            input.dispatchEvent(new Event('change', { bubbles: true }));
        }
    });

    /* ── 4. Legacy .ui-table Scroll Wrapper & Bottom Nav Body State ── */
    function wrapLegacyTables(root) {
        var scope = root || document;
        if (!scope.querySelectorAll) return;
        scope.querySelectorAll('table.ui-table').forEach(function (table) {
            if (table.classList.contains('ui-desktop-table')) return;
            if (table.closest('.ui-desktop-table, .ui-table-scroll, .ui-table-wrap, .table-scroll, .table-wrap, .table-responsive')) {
                return;
            }
            var parent = table.parentNode;
            if (!parent) return;
            var wrap = document.createElement('div');
            wrap.className = 'ui-table-wrap';
            parent.insertBefore(wrap, table);
            wrap.appendChild(table);
        });
    }

    function syncBottomNavClass() {
        if (!document.body) return;
        var hasNav = Boolean(document.querySelector('.mobile-bottom-nav, .bottom-nav, [data-bottom-nav]'));
        document.body.classList.toggle('has-bottom-nav', hasNav);
    }

    function initPageEnhancements(root) {
        syncBottomNavClass();
        wrapLegacyTables(root);
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', function () { initPageEnhancements(document); });
    } else {
        initPageEnhancements(document);
    }

    document.addEventListener('htmx:afterSwap', function (e) {
        var target = (e && e.detail && e.detail.target) ? e.detail.target : document;
        initPageEnhancements(target);
    });

    window.MobileUI = {
        openSheet: openSheet,
        closeSheet: closeSheet,
        closeAllSheets: closeAllSheets,
        startProgress: startProgress,
        doneProgress: doneProgress,
        wrapLegacyTables: wrapLegacyTables
    };
})();
