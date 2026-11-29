/* ═══════════════════════════════════════════════════════════════════════════
   باکس تاریخ شمسی — سه فیلد سال / ماه / روز + ورودی مخفی YYYY/MM/DD
   دقیقاً مثل باکس تاریخ «ثبت فاکتور نقدی» با سازگاری کامل با موبایل/اندروید:
     - مقدار اولیهٔ مخفی به سه فیلد شکسته می‌شود
     - حین تایپ یا پاک‌کردن، مقادیر ماه/روز خودبه‌خود بازنویسی نمی‌شوند
     - با فوکوس/لمس هر فیلد، متن آن انتخاب می‌شود تا تایپ یا پاک‌کردن ساده باشد
     - سال که ۴ رقم شد → ماه، ماه که ۲ رقم شد → روز (فقط هنگام تایپ روبه‌جلو)
     - در blur یا قبل از ارسال فرم، سه فیلد نرمال و در ورودی مخفی ترکیب می‌شوند
   راه‌اندازی خودکار روی هر [data-jalali-group] انجام می‌شود.
   ═══════════════════════════════════════════════════════════════════════════ */
(function () {
    'use strict';

    function normalizeDigits(value) {
        return String(value || '')
            .replace(/[۰-۹]/g, function (c) { return String(c.charCodeAt(0) - 0x06F0); })
            .replace(/[٠-٩]/g, function (c) { return String(c.charCodeAt(0) - 0x0660); });
    }

    function digitsOnly(value) {
        return normalizeDigits(value).replace(/\D/g, '');
    }

    function pad2(value) {
        return String(value).padStart(2, '0');
    }

    function maxDayForMonth(mNum) {
        return mNum <= 6 ? 31 : 30;
    }

    function selectAll(el) {
        if (!el || !el.value) return;
        try {
            el.setSelectionRange(0, el.value.length);
        } catch (err) {
            try { el.select(); } catch (err2) {}
        }
    }

    function setCaretEnd(el) {
        if (!el) return;
        var len = el.value.length;
        try {
            el.setSelectionRange(len, len);
        } catch (err) {}
    }

    function initGroup(group) {
        if (!group || group.getAttribute('data-jd-ready') === '1') return;
        group.setAttribute('data-jd-ready', '1');

        var hiddenId = group.getAttribute('data-jalali-group');
        var hidden = hiddenId ? document.getElementById(hiddenId) : null;
        if (!hidden) return;

        var year = group.querySelector('input[data-jd="year"]');
        var month = group.querySelector('input[data-jd="month"]');
        var day = group.querySelector('input[data-jd="day"]');
        if (!year || !month || !day) return;

        var fields = [
            { el: year,  maxLen: 4, prev: null,  next: month, kind: 'year'  },
            { el: month, maxLen: 2, prev: year,  next: day,   kind: 'month' },
            { el: day,   maxLen: 2, prev: month, next: null,  kind: 'day'   }
        ];

        function fillFromHidden() {
            var raw = normalizeDigits(hidden.value).trim();
            if (!raw) return;
            var datePart = raw.split('T')[0].split(' ')[0];
            var parts = datePart.split(/[\/\-]/);
            if (parts.length === 3) {
                year.value = digitsOnly(parts[0]).slice(0, 4);
                month.value = digitsOnly(parts[1]).slice(0, 2);
                day.value = digitsOnly(parts[2]).slice(0, 2);
            }
        }

        // به‌روزرسانی ورودی مخفی بدون تغییر دادن مقدار فیلدهایی که کاربر در حال ویرایش آنهاست
        function syncHidden() {
            var y = digitsOnly(year.value).slice(0, 4);
            var m = digitsOnly(month.value).slice(0, 2);
            var d = digitsOnly(day.value).slice(0, 2);
            if (y.length === 4 && m && d) {
                var mNum = parseInt(m, 10);
                var dNum = parseInt(d, 10);
                if (!isNaN(mNum) && !isNaN(dNum) && mNum >= 1 && dNum >= 1) {
                    if (mNum > 12) mNum = 12;
                    var maxD = maxDayForMonth(mNum);
                    if (dNum > maxD) dNum = maxD;
                    hidden.value = y + '/' + pad2(mNum) + '/' + pad2(dNum);
                    return;
                }
            }
            hidden.value = '';
        }

        // نرمال‌سازی و دو‌رقمی‌کردن فقط هنگام خروج از فیلد (blur) یا ارسال فرم
        function normalizeField(kind) {
            if (kind === 'year') {
                year.value = digitsOnly(year.value).slice(0, 4);
            } else if (kind === 'month') {
                var m = digitsOnly(month.value).slice(0, 2);
                if (!m) {
                    month.value = '';
                } else {
                    var mNum = parseInt(m, 10);
                    if (isNaN(mNum) || mNum < 1) mNum = 1;
                    if (mNum > 12) mNum = 12;
                    month.value = pad2(mNum);
                }
            } else if (kind === 'day') {
                var d = digitsOnly(day.value).slice(0, 2);
                if (!d) {
                    day.value = '';
                } else {
                    var mRaw = digitsOnly(month.value);
                    var mVal = mRaw ? parseInt(mRaw, 10) : 1;
                    if (isNaN(mVal) || mVal < 1) mVal = 1;
                    if (mVal > 12) mVal = 12;
                    var dNum = parseInt(d, 10);
                    if (isNaN(dNum) || dNum < 1) dNum = 1;
                    var maxD = maxDayForMonth(mVal);
                    if (dNum > maxD) dNum = maxD;
                    day.value = pad2(dNum);
                }
            }
            syncHidden();
        }

        function normalizeAll() {
            normalizeField('year');
            normalizeField('month');
            normalizeField('day');
        }

        function focusField(target, selectContent) {
            if (!target) return;
            target._jdSkipSelect = !selectContent;
            target.focus();
            if (selectContent) {
                selectAll(target);
            } else {
                setCaretEnd(target);
            }
        }

        var pointerEventName = window.PointerEvent ? 'pointerdown' : 'mousedown';

        fields.forEach(function (cfg) {
            var el = cfg.el;
            var state = {
                fromPointer: false,
                untouched: false,
                focusVal: '',
                prevVal: el.value
            };

            el.addEventListener(pointerEventName, function () {
                if (document.activeElement === el) {
                    // لمس دوم روی فیلدِ در حال فوکوس → اجازهٔ قرار دادن دستی مکان‌نما
                    state.fromPointer = false;
                    state.untouched = false;
                } else {
                    state.fromPointer = true;
                }
            });

            el.addEventListener('focus', function () {
                state.focusVal = el.value;
                state.prevVal = el.value;
                if (el._jdSkipSelect) {
                    el._jdSkipSelect = false;
                    state.untouched = false;
                    state.fromPointer = false;
                    return;
                }
                state.untouched = true;
                selectAll(el);
                setTimeout(function () {
                    if (document.activeElement === el && state.untouched) {
                        selectAll(el);
                    }
                }, 0);
            });

            el.addEventListener('mouseup', function (ev) {
                if (state.fromPointer) {
                    ev.preventDefault();
                    selectAll(el);
                }
            });

            el.addEventListener('click', function () {
                if (state.fromPointer) {
                    state.fromPointer = false;
                    if (state.untouched) {
                        selectAll(el);
                    }
                }
            });

            el.addEventListener('paste', function (ev) {
                var cd = ev.clipboardData || window.clipboardData;
                if (!cd) return;
                var text = normalizeDigits(cd.getData('text') || '').trim();
                var m = text.match(/^(\d{4})[\/\-](\d{1,2})[\/\-](\d{1,2})$/);
                if (m) {
                    ev.preventDefault();
                    year.value = m[1];
                    month.value = m[2];
                    day.value = m[3];
                    state.untouched = false;
                    state.fromPointer = false;
                    normalizeAll();
                    focusField(day, false);
                }
            });

            el.addEventListener('keydown', function (ev) {
                if (ev.key === 'Backspace' || ev.keyCode === 8) {
                    if (el.value === '' && cfg.prev) {
                        ev.preventDefault();
                        focusField(cfg.prev, false);
                    }
                } else if (ev.key === 'ArrowLeft' && cfg.prev) {
                    if (typeof el.selectionStart === 'number' && el.selectionStart === 0 && el.selectionEnd === 0) {
                        ev.preventDefault();
                        focusField(cfg.prev, false);
                    }
                } else if (ev.key === 'ArrowRight' && cfg.next) {
                    if (typeof el.selectionStart === 'number' && el.selectionStart === el.value.length && el.selectionEnd === el.value.length) {
                        ev.preventDefault();
                        focusField(cfg.next, true);
                    }
                }
            });

            el.addEventListener('input', function (ev) {
                var raw = el.value;
                var caret = (typeof el.selectionStart === 'number') ? el.selectionStart : raw.length;
                var digitsBeforeCaret = digitsOnly(raw.slice(0, caret)).length;
                var cleaned = digitsOnly(raw);
                var inputType = (ev && ev.inputType) ? ev.inputType : '';
                var isDeleting = inputType.indexOf('delete') === 0;

                // اگر کیبورد اندروید انتخاب اولیه را نادیده گرفت و رقم تازه به مقدار قبلی چسبید،
                // مقدار قبلی را با رقم تازه جایگزین کن تا کاربر معطل پاک‌کردن نشود
                if (state.untouched && !isDeleting && state.focusVal &&
                    state.focusVal.length >= cfg.maxLen && cleaned.length > cfg.maxLen) {
                    if (cleaned.indexOf(state.focusVal) === 0) {
                        cleaned = cleaned.slice(state.focusVal.length);
                        digitsBeforeCaret = cleaned.length;
                    } else if (cleaned.slice(cleaned.length - state.focusVal.length) === state.focusVal) {
                        cleaned = cleaned.slice(0, cleaned.length - state.focusVal.length);
                        digitsBeforeCaret = cleaned.length;
                    }
                }

                if (cleaned.length > cfg.maxLen) {
                    cleaned = cleaned.slice(0, cfg.maxLen);
                    if (digitsBeforeCaret > cleaned.length) digitsBeforeCaret = cleaned.length;
                }

                if (el.value !== cleaned) {
                    el.value = cleaned;
                    if (document.activeElement === el) {
                        try {
                            el.setSelectionRange(digitsBeforeCaret, digitsBeforeCaret);
                        } catch (err) {}
                    }
                }

                var grew = cleaned.length > state.prevVal.length;
                state.untouched = false;
                state.fromPointer = false;
                state.prevVal = cleaned;

                syncHidden();

                if (!isDeleting && grew && cleaned.length === cfg.maxLen && cfg.next) {
                    focusField(cfg.next, true);
                }
            });

            el.addEventListener('blur', function () {
                state.fromPointer = false;
                state.untouched = false;
                normalizeField(cfg.kind);
                state.prevVal = el.value;
            });
        });

        var form = group.closest('form');
        if (form) form.addEventListener('submit', normalizeAll);

        fillFromHidden();
        if (hidden.value) {
            var initY = digitsOnly(year.value);
            var initM = parseInt(digitsOnly(month.value), 10);
            var initD = parseInt(digitsOnly(day.value), 10);
            if (initY.length === 4 && initM >= 1 && initM <= 12 && initD >= 1 && initD <= maxDayForMonth(initM)) {
                normalizeAll();
            }
        }
    }

    function initAll(root) {
        var scope = root || document;
        var groups = scope.querySelectorAll('[data-jalali-group]');
        for (var i = 0; i < groups.length; i++) initGroup(groups[i]);
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', function () { initAll(); });
    } else {
        initAll();
    }

    // برای استفادهٔ دستی پس از افزودن داینامیک باکس
    window.initJalaliDateGroups = initAll;
})();
