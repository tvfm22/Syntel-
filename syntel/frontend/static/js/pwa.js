/* Kuker PWA Core — Service Worker registration, Updates, Install & Cache Purge */
(function () {
    'use strict';

    var INSTALL_DISMISSED_KEY = 'kuker_pwa_install_dismissed_at';
    var INSTALL_DISMISS_TTL_MS = 7 * 24 * 60 * 60 * 1000; // 7 days
    var deferredPrompt = null;
    var refreshingOnSwChange = false;
    var swRegistration = null;

    function isStandaloneMode() {
        return Boolean(
            (window.matchMedia && window.matchMedia('(display-mode: standalone)').matches) ||
            window.navigator.standalone === true
        );
    }

    function isIosSafari() {
        var ua = window.navigator.userAgent || '';
        var isAppleMobile = /iphone|ipad|ipod/i.test(ua) ||
            (window.navigator.platform === 'MacIntel' && window.navigator.maxTouchPoints > 1);
        if (!isAppleMobile) return false;
        // Exclude third-party iOS browsers that don't expose native Safari Share -> Add to Home Screen cleanly,
        // while keeping standard Safari / WebKit.
        var isCriOS = /crios/i.test(ua);
        var isFxiOS = /fxios/i.test(ua);
        return !isCriOS && !isFxiOS;
    }

    function isMobilePhone() {
        var ua = window.navigator.userAgent || '';
        if (/android.*mobile|iphone|ipod|blackberry|iemobile|opera mini|webos/i.test(ua)) {
            return true;
        }
        return /iphone|ipod/i.test(ua) && isIosSafari();
    }

    function wasInstallBannerDismissed() {
        try {
            var raw = window.localStorage.getItem(INSTALL_DISMISSED_KEY);
            if (!raw) return false;
            var ts = Number(raw);
            if (!isFinite(ts)) return true;
            return (Date.now() - ts) < INSTALL_DISMISS_TTL_MS;
        } catch (err) {
            return false;
        }
    }

    function markInstallBannerDismissed() {
        try {
            window.localStorage.setItem(INSTALL_DISMISSED_KEY, String(Date.now()));
        } catch (err) {}
    }

    function injectPwaStyles() {
        if (document.getElementById('kuker-pwa-styles')) return;
        var style = document.createElement('style');
        style.id = 'kuker-pwa-styles';
        style.textContent = [
            '.kuker-pwa-toast {',
            '  position: fixed;',
            '  left: 16px;',
            '  right: 16px;',
            '  bottom: calc(16px + env(safe-area-inset-bottom, 0px));',
            '  max-width: 440px;',
            '  margin: 0 auto;',
            '  z-index: 10050;',
            '  background: #FFFFFF;',
            '  color: #0F172A;',
            '  border: 1px solid #E2E8F0;',
            '  border-radius: 16px;',
            '  box-shadow: 0 12px 30px rgba(15, 23, 42, 0.14);',
            '  padding: 12px 14px;',
            '  display: flex;',
            '  align-items: center;',
            '  justify-content: space-between;',
            '  gap: 10px;',
            '  font-family: "Vazir", -apple-system, BlinkMacSystemFont, sans-serif;',
            '  direction: rtl;',
            '}',
            '.kuker-pwa-toast-text {',
            '  font-size: 0.88rem;',
            '  font-weight: 700;',
            '  color: #0F172A;',
            '  line-height: 1.5;',
            '}',
            '.kuker-pwa-toast-sub {',
            '  display: block;',
            '  font-size: 0.76rem;',
            '  font-weight: 500;',
            '  color: #64748B;',
            '}',
            '.kuker-pwa-toast-actions {',
            '  display: flex;',
            '  align-items: center;',
            '  gap: 6px;',
            '  flex-shrink: 0;',
            '}',
            '.kuker-pwa-btn-primary {',
            '  min-height: 44px;',
            '  padding: 8px 14px;',
            '  border: none;',
            '  border-radius: 10px;',
            '  background: linear-gradient(135deg, #8B5CF6, #7C3AED);',
            '  color: #FFFFFF;',
            '  font-family: inherit;',
            '  font-size: 0.84rem;',
            '  font-weight: 700;',
            '  cursor: pointer;',
            '  white-space: nowrap;',
            '  touch-action: manipulation;',
            '}',
            '.kuker-pwa-btn-ghost {',
            '  min-height: 44px;',
            '  min-width: 44px;',
            '  padding: 8px 10px;',
            '  border: 1px solid #E2E8F0;',
            '  border-radius: 10px;',
            '  background: #F8FAFC;',
            '  color: #64748B;',
            '  font-family: inherit;',
            '  font-size: 0.82rem;',
            '  font-weight: 600;',
            '  cursor: pointer;',
            '  touch-action: manipulation;',
            '}',
            '.kuker-ios-modal-backdrop {',
            '  position: fixed;',
            '  inset: 0;',
            '  z-index: 10060;',
            '  background: rgba(15, 23, 42, 0.5);',
            '  display: flex;',
            '  align-items: flex-end;',
            '  justify-content: center;',
            '  padding: 16px 16px calc(16px + env(safe-area-inset-bottom, 0px));',
            '  font-family: "Vazir", -apple-system, BlinkMacSystemFont, sans-serif;',
            '  direction: rtl;',
            '}',
            '.kuker-ios-modal-card {',
            '  width: 100%;',
            '  max-width: 420px;',
            '  background: #FFFFFF;',
            '  border-radius: 20px;',
            '  padding: 22px 20px;',
            '  box-shadow: 0 20px 40px rgba(15, 23, 42, 0.22);',
            '  border: 1px solid #E2E8F0;',
            '}',
            '.kuker-ios-modal-title {',
            '  font-size: 1.05rem;',
            '  font-weight: 800;',
            '  color: #0F172A;',
            '  margin-bottom: 12px;',
            '}',
            '.kuker-ios-steps {',
            '  list-style: none;',
            '  margin: 0 0 18px;',
            '  padding: 0;',
            '  display: flex;',
            '  flex-direction: column;',
            '  gap: 10px;',
            '}',
            '.kuker-ios-step {',
            '  display: flex;',
            '  align-items: center;',
            '  gap: 10px;',
            '  background: #F4F6FB;',
            '  border: 1px solid #E2E8F0;',
            '  border-radius: 12px;',
            '  padding: 11px 12px;',
            '  font-size: 0.88rem;',
            '  font-weight: 600;',
            '  color: #0F172A;',
            '}',
            '.kuker-ios-step-badge {',
            '  width: 28px;',
            '  height: 28px;',
            '  border-radius: 8px;',
            '  background: rgba(139, 92, 246, 0.14);',
            '  color: #7C3AED;',
            '  display: inline-flex;',
            '  align-items: center;',
            '  justify-content: center;',
            '  font-weight: 800;',
            '  flex-shrink: 0;',
            '}'
        ].join('\n');
        document.head.appendChild(style);
    }

    function revealInstallButtons() {
        if (isStandaloneMode() || !isMobilePhone()) return;
        document.querySelectorAll('[data-pwa-install-btn]').forEach(function (el) {
            el.hidden = false;
            el.removeAttribute('hidden');
            el.classList.remove('d-none', 'is-hidden', 'hidden');
            if (el.style && el.style.display === 'none') {
                el.style.display = '';
            }
            if (window.getComputedStyle && window.getComputedStyle(el).display === 'none') {
                el.style.display = 'inline-flex';
            }
            el.setAttribute('aria-hidden', 'false');
        });
    }

    function hideInstallButtons() {
        document.querySelectorAll('[data-pwa-install-btn]').forEach(function (el) {
            el.hidden = true;
            el.setAttribute('aria-hidden', 'true');
        });
    }

    function removeBanner(id) {
        var existing = document.getElementById(id);
        if (existing && existing.parentNode) {
            existing.parentNode.removeChild(existing);
        }
    }

    function showUpdateToast(waitingWorker) {
        if (!waitingWorker || !document.body) return;
        injectPwaStyles();
        removeBanner('kuker-pwa-update-toast');

        var toast = document.createElement('div');
        toast.id = 'kuker-pwa-update-toast';
        toast.className = 'kuker-pwa-toast';
        toast.setAttribute('role', 'status');
        toast.setAttribute('aria-live', 'polite');

        var textWrap = document.createElement('div');
        textWrap.className = 'kuker-pwa-toast-text';
        textWrap.textContent = 'نسخه جدید آماده است';
        var sub = document.createElement('span');
        sub.className = 'kuker-pwa-toast-sub';
        sub.textContent = 'برای دریافت آخرین تغییرات بروزرسانی کنید';
        textWrap.appendChild(sub);

        var actions = document.createElement('div');
        actions.className = 'kuker-pwa-toast-actions';

        var updateBtn = document.createElement('button');
        updateBtn.type = 'button';
        updateBtn.className = 'kuker-pwa-btn-primary';
        updateBtn.textContent = 'بروزرسانی';
        updateBtn.addEventListener('click', function () {
            updateBtn.disabled = true;
            updateBtn.textContent = 'در حال بروزرسانی...';
            waitingWorker.postMessage({ type: 'SKIP_WAITING' });
        });

        var closeBtn = document.createElement('button');
        closeBtn.type = 'button';
        closeBtn.className = 'kuker-pwa-btn-ghost';
        closeBtn.setAttribute('aria-label', 'بستن');
        closeBtn.textContent = 'بعداً';
        closeBtn.addEventListener('click', function () {
            removeBanner('kuker-pwa-update-toast');
        });

        actions.appendChild(updateBtn);
        actions.appendChild(closeBtn);
        toast.appendChild(textWrap);
        toast.appendChild(actions);
        document.body.appendChild(toast);
    }

    function showIosInstallModal() {
        if (!document.body) return;
        injectPwaStyles();
        removeBanner('kuker-ios-install-modal');

        var backdrop = document.createElement('div');
        backdrop.id = 'kuker-ios-install-modal';
        backdrop.className = 'kuker-ios-modal-backdrop';
        backdrop.setAttribute('role', 'dialog');
        backdrop.setAttribute('aria-modal', 'true');
        backdrop.setAttribute('aria-labelledby', 'kukerIosInstallTitle');

        var card = document.createElement('div');
        card.className = 'kuker-ios-modal-card';

        var title = document.createElement('h2');
        title.id = 'kukerIosInstallTitle';
        title.className = 'kuker-ios-modal-title';
        title.textContent = 'نصب در آیفون';

        var list = document.createElement('ol');
        list.className = 'kuker-ios-steps';

        var step1 = document.createElement('li');
        step1.className = 'kuker-ios-step';
        step1.innerHTML = '<span class="kuker-ios-step-badge">۱</span><span>۱. دکمه Share را در نوار پایین مرورگر بزنید</span>';

        var step2 = document.createElement('li');
        step2.className = 'kuker-ios-step';
        step2.innerHTML = '<span class="kuker-ios-step-badge">۲</span><span>۲. گزینه Add to Home Screen را انتخاب کنید</span>';

        list.appendChild(step1);
        list.appendChild(step2);

        var closeBtn = document.createElement('button');
        closeBtn.type = 'button';
        closeBtn.className = 'kuker-pwa-btn-primary';
        closeBtn.style.width = '100%';
        closeBtn.textContent = 'متوجه شدم';

        function closeModal() {
            removeBanner('kuker-ios-install-modal');
            document.removeEventListener('keydown', onEsc);
        }

        function onEsc(e) {
            if (e.key === 'Escape') {
                closeModal();
            }
        }

        closeBtn.addEventListener('click', closeModal);
        backdrop.addEventListener('click', function (e) {
            if (e.target === backdrop) closeModal();
        });
        document.addEventListener('keydown', onEsc);

        card.appendChild(title);
        card.appendChild(list);
        card.appendChild(closeBtn);
        backdrop.appendChild(card);
        document.body.appendChild(backdrop);
    }

    function showInstallBanner() {
        if (!document.body || isStandaloneMode() || !isMobilePhone() || wasInstallBannerDismissed()) return;
        if (window.location.pathname === '/offline/') return;
        injectPwaStyles();
        if (document.getElementById('kuker-pwa-install-banner')) return;

        var banner = document.createElement('div');
        banner.id = 'kuker-pwa-install-banner';
        banner.className = 'kuker-pwa-toast';
        banner.setAttribute('role', 'region');
        banner.setAttribute('aria-label', 'نصب اپلیکیشن');

        var textWrap = document.createElement('div');
        textWrap.className = 'kuker-pwa-toast-text';
        textWrap.textContent = 'نصب اپلیکیشن Kuker';
        var sub = document.createElement('span');
        sub.className = 'kuker-pwa-toast-sub';
        sub.textContent = 'دسترسی سریع و تمام‌صفحه روی موبایل';
        textWrap.appendChild(sub);

        var actions = document.createElement('div');
        actions.className = 'kuker-pwa-toast-actions';

        var installBtn = document.createElement('button');
        installBtn.type = 'button';
        installBtn.className = 'kuker-pwa-btn-primary';
        installBtn.textContent = 'نصب';
        installBtn.addEventListener('click', function () {
            triggerInstallFlow();
        });

        var dismissBtn = document.createElement('button');
        dismissBtn.type = 'button';
        dismissBtn.className = 'kuker-pwa-btn-ghost';
        dismissBtn.textContent = 'بعداً';
        dismissBtn.addEventListener('click', function () {
            markInstallBannerDismissed();
            removeBanner('kuker-pwa-install-banner');
        });

        actions.appendChild(installBtn);
        actions.appendChild(dismissBtn);
        banner.appendChild(textWrap);
        banner.appendChild(actions);
        document.body.appendChild(banner);
    }

    function triggerInstallFlow() {
        if (!isMobilePhone()) return;
        if (deferredPrompt) {
            var promptEvent = deferredPrompt;
            deferredPrompt = null;
            promptEvent.prompt();
            if (promptEvent.userChoice && typeof promptEvent.userChoice.then === 'function') {
                promptEvent.userChoice.then(function (choiceResult) {
                    removeBanner('kuker-pwa-install-banner');
                    if (choiceResult && choiceResult.outcome === 'accepted') {
                        hideInstallButtons();
                    }
                }).catch(function () {});
            }
            return;
        }
        if (isIosSafari() && !isStandaloneMode()) {
            showIosInstallModal();
        }
    }

    function clearDynamicCache() {
        try {
            if ('serviceWorker' in navigator) {
                if (navigator.serviceWorker.controller) {
                    navigator.serviceWorker.controller.postMessage({ type: 'CLEAR_DYNAMIC_CACHE' });
                } else if (swRegistration && swRegistration.active) {
                    swRegistration.active.postMessage({ type: 'CLEAR_DYNAMIC_CACHE' });
                }
            }
        } catch (err) {}

        try {
            if ('caches' in window && window.caches && typeof window.caches.keys === 'function') {
                window.caches.keys().then(function (keys) {
                    return Promise.all(
                        keys
                            .filter(function (key) { return key.indexOf('kuker-static-') !== 0; })
                            .map(function (key) { return window.caches.delete(key); })
                    );
                }).catch(function () {});
            }
        } catch (err) {}
    }

    // Shared Contract: [data-pwa-install-btn] click delegation
    document.addEventListener('click', function (event) {
        var installTrigger = event.target && event.target.closest
            ? event.target.closest('[data-pwa-install-btn]')
            : null;
        if (installTrigger) {
            event.preventDefault();
            triggerInstallFlow();
            return;
        }

        var clearTrigger = event.target && event.target.closest
            ? event.target.closest('[data-pwa-clear-cache], a[href*="logout"]')
            : null;
        if (clearTrigger && clearTrigger.tagName !== 'FORM') {
            clearDynamicCache();
        }
    }, true);

    // Shared Contract: clear dynamic cache on logout form submission or [data-pwa-clear-cache] submit
    document.addEventListener('submit', function (event) {
        var form = event.target;
        if (!form || form.tagName !== 'FORM') return;
        var action = (form.getAttribute('action') || '').toLowerCase();
        var hasClearAttr = form.hasAttribute('data-pwa-clear-cache');
        if (hasClearAttr || action.indexOf('logout') !== -1) {
            clearDynamicCache();
        }
    }, true);

    window.addEventListener('beforeinstallprompt', function (event) {
        event.preventDefault();
        if (!isMobilePhone()) {
            deferredPrompt = null;
            hideInstallButtons();
            return;
        }
        deferredPrompt = event;
        revealInstallButtons();
        if (document.readyState === 'loading') {
            document.addEventListener('DOMContentLoaded', showInstallBanner, { once: true });
        } else {
            showInstallBanner();
        }
    });

    window.addEventListener('appinstalled', function () {
        deferredPrompt = null;
        removeBanner('kuker-pwa-install-banner');
        hideInstallButtons();
    });

    function onDomReady() {
        if (isStandaloneMode() || !isMobilePhone()) {
            hideInstallButtons();
        } else if (deferredPrompt || isIosSafari()) {
            revealInstallButtons();
        }
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', onDomReady);
    } else {
        onDomReady();
    }

    // Register Service Worker
    if ('serviceWorker' in navigator) {
        navigator.serviceWorker.addEventListener('controllerchange', function () {
            if (refreshingOnSwChange) return;
            refreshingOnSwChange = true;
            window.location.reload();
        });

        var registerSw = function () {
            navigator.serviceWorker.register('/sw.js', { scope: '/' })
                .then(function (registration) {
                    swRegistration = registration;
                    if (registration.waiting && navigator.serviceWorker.controller) {
                        showUpdateToast(registration.waiting);
                    }
                    registration.addEventListener('updatefound', function () {
                        var newWorker = registration.installing;
                        if (!newWorker) return;
                        newWorker.addEventListener('statechange', function () {
                            if (newWorker.state === 'installed' && navigator.serviceWorker.controller) {
                                showUpdateToast(newWorker);
                            }
                        });
                    });
                })
                .catch(function () {});
        };

        if (document.readyState === 'complete') {
            registerSw();
        } else {
            window.addEventListener('load', registerSw, { once: true });
        }
    }

    window.KukerPWA = {
        clearDynamicCache: clearDynamicCache,
        triggerInstall: triggerInstallFlow,
        showIosInstallModal: showIosInstallModal,
        revealInstallButtons: revealInstallButtons
    };
})();
