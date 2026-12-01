    function dismissAlert(el) {
        if (!el || el.dataset.dismissing === '1') return;
        el.dataset.dismissing = '1';
        el.classList.add('alert-fading');
        setTimeout(function() { el.remove(); }, 380);
    }
    // اعلان‌ها بعد از ۴ ثانیه خودکار محو می‌شوند + پشتیبانی از سوایپ برای بستن در موبایل
    (function() {
        var alerts = document.querySelectorAll('[data-alert]');
        if (alerts.length) {
            setTimeout(function() { alerts.forEach(function(a) { dismissAlert(a); }); }, 4000);
            alerts.forEach(function(alertEl) {
                var startX = 0;
                var startY = 0;
                var tracking = false;
                alertEl.addEventListener('touchstart', function(e) {
                    if (window.innerWidth >= 1024 || !e.touches || !e.touches.length) return;
                    startX = e.touches[0].clientX;
                    startY = e.touches[0].clientY;
                    tracking = true;
                    alertEl.style.transition = 'none';
                }, { passive: true });
                alertEl.addEventListener('touchmove', function(e) {
                    if (!tracking || !e.touches || !e.touches.length) return;
                    var dx = e.touches[0].clientX - startX;
                    var dy = e.touches[0].clientY - startY;
                    if (dy > 0 && Math.abs(dy) >= Math.abs(dx)) {
                        alertEl.style.transform = 'translateY(' + Math.min(dy, 60) + 'px)';
                        alertEl.style.opacity = String(Math.max(0.25, 1 - dy / 80));
                    } else if (Math.abs(dx) > 8) {
                        alertEl.style.transform = 'translateX(' + dx + 'px)';
                        alertEl.style.opacity = String(Math.max(0.25, 1 - Math.abs(dx) / 140));
                    }
                }, { passive: true });
                alertEl.addEventListener('touchend', function(e) {
                    if (!tracking) return;
                    tracking = false;
                    alertEl.style.transition = '';
                    var touch = (e.changedTouches && e.changedTouches[0]) ? e.changedTouches[0] : null;
                    var dx = touch ? (touch.clientX - startX) : 0;
                    var dy = touch ? (touch.clientY - startY) : 0;
                    if (dy > 32 || Math.abs(dx) > 56) {
                        dismissAlert(alertEl);
                    } else {
                        alertEl.style.transform = '';
                        alertEl.style.opacity = '';
                    }
                }, { passive: true });
            });
        }
    })();


function setSidebarState(isOpen, restoreFocus) {
        var sidebar = document.getElementById('sidebar');
        var overlay = document.getElementById('sidebarOverlay');
        var toggle = document.getElementById('menuToggle');
        if (!sidebar) return;

        sidebar.style.transition = '';
        sidebar.style.transform = '';
        if (overlay) overlay.style.opacity = '';

        var drawerToggles = document.querySelectorAll('[data-mobile-drawer-toggle]');

        if (!isOpen) {
            // ── Close ──
            sidebar.classList.remove('open');
            if (overlay) overlay.classList.remove('show');
            document.body.classList.remove('menu-open');
            if (toggle) {
                toggle.setAttribute('aria-expanded', 'false');
                toggle.setAttribute('aria-label', 'باز کردن منو');
                var icon = toggle.querySelector('i');
                if (icon) icon.className = 'fas fa-bars';
                if (restoreFocus) {
                    setTimeout(function() {
                        if (toggle.offsetParent !== null) toggle.focus();
                    }, 100);
                }
            }
            drawerToggles.forEach(function(btn) {
                btn.setAttribute('aria-expanded', 'false');
            });
        } else {
            // ── Open ──
            sidebar.classList.add('open');
            if (overlay) overlay.classList.add('show');
            document.body.classList.add('menu-open');
            if (toggle) {
                toggle.setAttribute('aria-expanded', 'true');
                toggle.setAttribute('aria-label', 'بستن منو');
                var icon = toggle.querySelector('i');
                if (icon) icon.className = 'fas fa-times';
            }
            drawerToggles.forEach(function(btn) {
                btn.setAttribute('aria-expanded', 'true');
            });
            setTimeout(function() {
                var firstNav = sidebar.querySelector('.nav-item');
                if (firstNav) firstNav.focus();
            }, 150);
        }
    }

/**
 * Toggle mobile sidebar open/close with animation.
 * Handles body scroll lock, ARIA states, and icon swap.
 */
function toggleSidebar() {
        var sidebar = document.getElementById('sidebar');
        if (!sidebar) return;
        var isOpen = sidebar.classList.contains('open');
        setSidebarState(!isOpen, isOpen);
    }

    // Close sidebar on Escape key
    document.addEventListener('keydown', function(e) {
        if (e.key === 'Escape') {
            var sidebar = document.getElementById('sidebar');
            if (sidebar && sidebar.classList.contains('open')) {
                setSidebarState(false, true);
                e.preventDefault();
            }
        }
    });

    function initMobileAppBar() {
        var topBar = document.getElementById('mobileTopBar');
        if (!topBar) return;

        var backBtn = document.getElementById('mobileBackBtn');
        var hasBack = Boolean(backBtn && (backBtn.getAttribute('href') || '').trim());
        if (hasBack) {
            topBar.classList.add('has-back-btn');
        }

        var headerActions = document.getElementById('mobileHeaderActions');
        if (headerActions && headerActions.children.length > 0) {
            topBar.classList.add('has-header-actions');
        }

        var titleEl = document.getElementById('mobileAppBarTitle');
        if (titleEl) {
            var rawTitle = (titleEl.textContent || '').trim();
            if (rawTitle) {
                titleEl.textContent = rawTitle;
                topBar.classList.add('has-mobile-title');
            } else if (hasBack) {
                var fallback = '';
                var heading = document.querySelector('.ui-title, .page-title');
                if (heading) {
                    var clone = heading.cloneNode(true);
                    clone.querySelectorAll('i, svg, .ui-pill, .badge, .ui-chip').forEach(function(n) { n.remove(); });
                    fallback = (clone.textContent || '').replace(/\s+/g, ' ').trim();
                }
                if (!fallback && document.title) {
                    fallback = document.title.replace(/\s*[-–|]\s*(Kuker|کوکر).*$/i, '').trim();
                }
                if (fallback) {
                    titleEl.textContent = fallback;
                    topBar.classList.add('has-mobile-title');
                }
            }
        }
    }

    function initSidebarSwipeToClose() {
        var sidebar = document.getElementById('sidebar');
        var overlay = document.getElementById('sidebarOverlay');
        if (!sidebar) return;

        var startX = 0;
        var startY = 0;
        var lastDx = 0;
        var isSwiping = false;
        var sidebarWidth = 296;

        sidebar.addEventListener('touchstart', function(e) {
            if (window.innerWidth >= 1024 || !sidebar.classList.contains('open')) return;
            if (!e.touches || e.touches.length !== 1) return;
            startX = e.touches[0].clientX;
            startY = e.touches[0].clientY;
            lastDx = 0;
            isSwiping = false;
            sidebarWidth = sidebar.offsetWidth || 296;
        }, { passive: true });

        sidebar.addEventListener('touchmove', function(e) {
            if (window.innerWidth >= 1024 || !sidebar.classList.contains('open')) return;
            if (!e.touches || e.touches.length !== 1) return;
            var dx = e.touches[0].clientX - startX;
            var dy = e.touches[0].clientY - startY;

            if (!isSwiping) {
                // RTL drawer closes by swiping right (dx > 0)
                if (dx > 10 && Math.abs(dx) > Math.abs(dy) * 1.15) {
                    isSwiping = true;
                    sidebar.style.transition = 'none';
                } else {
                    return;
                }
            }

            var clamped = Math.max(0, Math.min(dx, sidebarWidth));
            lastDx = clamped;
            sidebar.style.transform = 'translateX(' + clamped + 'px)';
            if (overlay) {
                var progress = Math.max(0, Math.min(1, 1 - clamped / sidebarWidth));
                overlay.style.opacity = String(progress);
            }
        }, { passive: true });

        function finishSwipe() {
            if (!isSwiping) return;
            isSwiping = false;
            sidebar.style.transition = '';
            sidebar.style.transform = '';
            if (overlay) overlay.style.opacity = '';
            if (lastDx > Math.min(80, sidebarWidth * 0.28)) {
                setSidebarState(false, false);
            }
            lastDx = 0;
        }

        sidebar.addEventListener('touchend', finishSwipe, { passive: true });
        sidebar.addEventListener('touchcancel', finishSwipe, { passive: true });
    }

    // DOM ready setup
    document.addEventListener('DOMContentLoaded', function() {
        initMobileAppBar();
        initSidebarSwipeToClose();

        // نمایش مینیمال تاریخ امروز بدون سال در نوار بالای موبایل
        var mobileDateEl = document.getElementById('mobileTopBarDateText');
        if (mobileDateEl) {
            try {
                mobileDateEl.textContent = new Intl.DateTimeFormat('fa-IR-u-nu-latn', {
                    month: 'long',
                    day: 'numeric'
                }).format(new Date());
            } catch (e) {}
        }

        // اسکرول خودکار منوی کناری به آیتم فعال تا کاربر همیشه جایگاه فعلی خود را ببیند
        var activeNavItem = document.querySelector('.sidebar-nav .nav-sub-item.active')
            || document.querySelector('.sidebar-nav .nav-item.active');
        if (activeNavItem && typeof activeNavItem.scrollIntoView === 'function') {
            try {
                activeNavItem.scrollIntoView({ block: 'nearest', behavior: 'auto' });
            } catch (e) {}
        }

        // Close sidebar on nav link click (mobile)
        document.querySelectorAll('.nav-item').forEach(function(link) {
            link.addEventListener('click', function() {
                var sidebar = document.getElementById('sidebar');
                if (sidebar && window.innerWidth < 1024 && sidebar.classList.contains('open')) {
                    setTimeout(function() {
                        setSidebarState(false, false);
                    }, 180);
                }
            });
        });

        // Window resize handler
        var resizeTimer;
        window.addEventListener('resize', function() {
            clearTimeout(resizeTimer);
            resizeTimer = setTimeout(function() {
                if (window.innerWidth >= 1024) {
                    var sidebar = document.getElementById('sidebar');
                    if (sidebar && sidebar.classList.contains('open')) {
                        setSidebarState(false, false);
                    }
                }
            }, 250);
        });
    });

    // Focus trap inside mobile sidebar when open
    document.addEventListener('keydown', function(e) {
        if (e.key === 'Tab') {
            var sidebar = document.getElementById('sidebar');
            if (!sidebar || !sidebar.classList.contains('open')) return;
            if (window.innerWidth >= 1024) return;

            var focusable = Array.prototype.filter.call(
                sidebar.querySelectorAll('a, button, [tabindex]:not([tabindex="-1"])'),
                function(el) { return el.offsetParent !== null; }
            );
            if (focusable.length === 0) return;

            var first = focusable[0];
            var last = focusable[focusable.length - 1];

            if (e.shiftKey) {
                if (document.activeElement === first) {
                    e.preventDefault();
                    last.focus();
                }
            } else {
                if (document.activeElement === last) {
                    e.preventDefault();
                    first.focus();
                }
            }
        }
    });


/* قفل سمت کلاینت فقط به‌عنوان لایهٔ دوم؛ گارد اصلی در سرور است. */
(function () {
    document.addEventListener('submit', function (event) {
        var form = event.target;
        if (!form.matches || !form.matches('form[data-lock-submit]')) return;
        if (form.dataset.submitting === '1') {
            event.preventDefault();
            return;
        }
        form.dataset.submitting = '1';
        setTimeout(function () {
            form.querySelectorAll('button[type="submit"], input[type="submit"]').forEach(function (button) {
                button.disabled = true;
            });
        }, 0);
    });
})();


/* جداکنندهٔ سه‌رقمی با کاما برای همهٔ فیلدهای مبلغ (با پشتیبانی اعداد فارسی/عربی و اعشار) */
(function () {
    function toAsciiDigits(value) {
        if (value === null || value === undefined) return '';
        return String(value)
            .replace(/[۰-۹]/g, function (d) { return String(d.charCodeAt(0) - 0x06F0); })
            .replace(/[٠-٩]/g, function (d) { return String(d.charCodeAt(0) - 0x0660); })
            .replace(/٫/g, '.');
    }

    function stripCommas(value) {
        return toAsciiDigits(value).replace(/[,،٬\s]/g, '');
    }

    function formatCommaString(rawValue, allowDecimal) {
        var text = toAsciiDigits(rawValue);
        if (!text) return '';

        if (!allowDecimal) {
            var digits = text.replace(/[^0-9]/g, '');
            if (!digits) return '';
            digits = digits.replace(/^0+(?=\d)/, '');
            return digits.replace(/\B(?=(\d{3})+(?!\d))/g, ',');
        }

        var cleaned = '';
        var seenDot = false;
        for (var i = 0; i < text.length; i++) {
            var ch = text.charAt(i);
            if (ch >= '0' && ch <= '9') {
                cleaned += ch;
            } else if (ch === '.' && !seenDot) {
                cleaned += '.';
                seenDot = true;
            }
        }
        if (!cleaned) return '';

        var dotIdx = cleaned.indexOf('.');
        if (dotIdx === -1) {
            var intOnly = cleaned.replace(/^0+(?=\d)/, '');
            return intOnly.replace(/\B(?=(\d{3})+(?!\d))/g, ',');
        }

        var intPart = cleaned.slice(0, dotIdx).replace(/^0+(?=\d)/, '');
        var decPart = cleaned.slice(dotIdx + 1);
        if (!intPart) intPart = '0';
        return intPart.replace(/\B(?=(\d{3})+(?!\d))/g, ',') + '.' + decPart;
    }

    function isDecimalInput(input) {
        if (!input) return false;
        if (input.dataset && input.dataset.commaInt === '1') return false;
        if (input.dataset && input.dataset.commaDecimal === '1') return true;
        return (input.getAttribute('inputmode') || '').toLowerCase() === 'decimal';
    }

    function applyCommaToInput(input) {
        if (!input) return;
        var allowDecimal = isDecimalInput(input);
        var raw = input.value;
        var isFocused = (document.activeElement === input) && (typeof input.selectionStart === 'number');
        var sigBefore = 0;
        var dotPrependAdjust = 0;

        if (isFocused) {
            var caret = input.selectionStart;
            var prefixAscii = toAsciiDigits(raw.slice(0, caret));
            var seenDot = false;
            var hasDigitBeforeDot = false;
            for (var i = 0; i < prefixAscii.length; i++) {
                var ch = prefixAscii.charAt(i);
                if (ch >= '0' && ch <= '9') {
                    sigBefore++;
                    if (!seenDot) hasDigitBeforeDot = true;
                } else if (allowDecimal && ch === '.' && !seenDot) {
                    sigBefore++;
                    seenDot = true;
                }
            }
            if (allowDecimal && seenDot && !hasDigitBeforeDot) {
                dotPrependAdjust = 1;
            }
        }

        var formatted = formatCommaString(raw, allowDecimal);
        if (formatted !== raw) {
            input.value = formatted;
            if (isFocused) {
                var targetSig = sigBefore + dotPrependAdjust;
                var newPos = 0;
                if (targetSig > 0) {
                    var seen = 0;
                    while (newPos < formatted.length && seen < targetSig) {
                        var fc = formatted.charAt(newPos);
                        if ((fc >= '0' && fc <= '9') || (allowDecimal && fc === '.')) {
                            seen++;
                        }
                        newPos++;
                    }
                }
                try {
                    input.setSelectionRange(newPos, newPos);
                } catch (err) {}
            }
        }
    }

    function formatAll(root) {
        var scope = root || document;
        scope.querySelectorAll('input.js-comma').forEach(function (input) {
            applyCommaToInput(input);
        });
    }

    function formatDisplayNumber(value) {
        if (value === null || value === undefined || value === '') return '0';
        var str = toAsciiDigits(String(value)).replace(/[,،٬\s]/g, '');
        var n = Number(str);
        if (!isFinite(n)) return String(value);
        var neg = str.charAt(0) === '-';
        var absStr = neg ? str.slice(1) : str;
        var parts = absStr.split('.');
        var intPart = (parts[0] || '0').replace(/^0+(?=\d)/, '');
        var fmtInt = intPart.replace(/\B(?=(\d{3})+(?!\d))/g, ',');
        var decPart = parts[1] !== undefined ? parts[1].replace(/0+$/, '') : '';
        var out = decPart ? fmtInt + '.' + decPart : fmtInt;
        return neg && out !== '0' ? '-' + out : out;
    }

    window.SyntelComma = {
        toAsciiDigits: toAsciiDigits,
        stripCommas: stripCommas,
        formatCommaString: formatCommaString,
        formatDisplayNumber: formatDisplayNumber,
        applyCommaToInput: applyCommaToInput,
        formatAll: formatAll
    };

    document.addEventListener('input', function (event) {
        var target = event.target;
        if (target && target.matches && target.matches('input.js-comma')) {
            applyCommaToInput(target);
        }
    });

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', function () { formatAll(document); });
    } else {
        formatAll(document);
    }
})();
