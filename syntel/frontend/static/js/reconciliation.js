/* ==========================================================================
   Reconciliation Module (کنترل مصرف و هدررفت)
   Vanilla JS: Period CRUD, Carry Over, MenuSection mapping,
   Chart.js 4.4.0 visualizations, Drill-down Modal, Mobile-friendly
   Section Counts (raw + prep), and Optional Warehouse Physical Counts.
   ========================================================================== */
(function () {
    'use strict';

    var bootstrapEl = document.getElementById('reconciliation-bootstrap');
    if (!bootstrapEl) return;

    var state;
    try {
        state = JSON.parse(bootstrapEl.textContent || '{}');
    } catch (err) {
        console.error('Failed to parse reconciliation bootstrap data:', err);
        return;
    }

    var urls = state.urls || {};
    var rootEl = document.getElementById('reconciliationRoot');
    var activeTab = (rootEl && rootEl.getAttribute('data-active-tab')) || 'report';
    var isFinalized = Boolean(state.isFinalized);

    var sectionPhase = 'opening';
    var sectionKind = 'all';
    var sectionSavedMap = {}; // key: 'p:' + id or 'k:' + id -> saved record

    var whPhase = 'opening';
    var whSavedState = {
        use_physical_count: false,
        adjustment_voucher_id: null,
        adjustment_voucher_number: '',
        itemsMap: {} // product_id -> record
    };

    var breakdownChart = null;
    var sectionChart = null;

    /* ── Digit & Number Helpers ── */
    function toEnDigits(str) {
        return String(str == null ? '' : str)
            .replace(/[۰-۹]/g, function (c) { return String(c.charCodeAt(0) - 0x06F0); })
            .replace(/[٠-٩]/g, function (c) { return String(c.charCodeAt(0) - 0x0660); })
            .replace(/٫/g, '.')
            .replace(/,/g, '');
    }

    function toNum(v) {
        if (v === null || v === undefined || v === '') return 0;
        var n = Number(toEnDigits(v));
        return isFinite(n) ? n : 0;
    }

    function fmtMoney(v) {
        var n = Math.round(toNum(v));
        return n.toLocaleString('en-US');
    }

    function fmtQty(v) {
        if (v === null || v === undefined || v === '') return '0';
        var n = toNum(v);
        if (!isFinite(n)) return '0';
        var fixed = Number(n.toFixed(2));
        return fixed.toLocaleString('en-US', { maximumFractionDigits: 2 });
    }

    function esc(s) {
        return String(s == null ? '' : s)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    /* ── CSRF & Fetch Helper ── */
    function getCookie(name) {
        var cookies = document.cookie ? document.cookie.split(';') : [];
        for (var i = 0; i < cookies.length; i++) {
            var c = cookies[i].trim();
            if (c.indexOf(name + '=') === 0) {
                return decodeURIComponent(c.substring(name.length + 1));
            }
        }
        return '';
    }

    function getCsrfToken() {
        var el = document.getElementById('rcCsrfToken') || document.querySelector('[name=csrfmiddlewaretoken]');
        return (el && el.value) ? el.value : getCookie('csrftoken');
    }

    function apiFetch(url, options) {
        options = options || {};
        var headers = Object.assign({
            'X-Requested-With': 'XMLHttpRequest',
            'X-CSRFToken': getCsrfToken()
        }, options.headers || {});
        if (options.method && options.method.toUpperCase() !== 'GET' && !(options.body instanceof FormData)) {
            headers['Content-Type'] = headers['Content-Type'] || 'application/json';
        }
        return fetch(url, Object.assign({}, options, { headers: headers }))
            .then(function (resp) {
                return resp.text().then(function (txt) {
                    var data = null;
                    try { data = txt ? JSON.parse(txt) : {}; } catch (e) { data = { ok: false, error: txt }; }
                    if (!resp.ok || (data && data.ok === false)) {
                        var msg = (data && (data.error || data.message)) || ('خطای سرور (' + resp.status + ')');
                        throw new Error(msg);
                    }
                    return data || { ok: true };
                });
            });
    }

    /* ── Toast Notifications ── */
    function showToast(msg, type) {
        var container = document.getElementById('rcToastContainer');
        if (!container) return;
        var toast = document.createElement('div');
        toast.className = 'rc-toast' + (type ? ' is-' + type : '');
        var icon = type === 'ok' ? 'fa-circle-check' : (type === 'danger' ? 'fa-triangle-exclamation' : 'fa-circle-info');
        toast.innerHTML = '<i class="fas ' + icon + '"></i><span>' + esc(msg) + '</span>';
        container.appendChild(toast);
        setTimeout(function () {
            if (toast.parentNode) toast.parentNode.removeChild(toast);
        }, 4200);
    }

    /* ── Modals & Jalali Date Group Sync ── */
    function syncJalaliGroupValue(groupId, val) {
        var hidden = document.getElementById(groupId);
        var group = document.querySelector('[data-jalali-group="' + groupId + '"]');
        if (!hidden || !group) return;
        hidden.value = val || '';
        var y = group.querySelector('input[data-jd="year"]');
        var m = group.querySelector('input[data-jd="month"]');
        var d = group.querySelector('input[data-jd="day"]');
        if (val) {
            var parts = toEnDigits(val).split(/[\/\-]/);
            if (parts.length === 3 && y && m && d) {
                y.value = parts[0];
                m.value = parts[1];
                d.value = parts[2];
            }
        }
    }

    function flushJalaliGroupToHidden(form) {
        if (!form) return;
        var groups = form.querySelectorAll('[data-jalali-group]');
        for (var i = 0; i < groups.length; i++) {
            var g = groups[i];
            var hiddenId = g.getAttribute('data-jalali-group');
            var hidden = hiddenId ? document.getElementById(hiddenId) : null;
            var y = g.querySelector('input[data-jd="year"]');
            var m = g.querySelector('input[data-jd="month"]');
            var d = g.querySelector('input[data-jd="day"]');
            if (hidden && y && m && d) {
                var ys = toEnDigits(y.value).replace(/\D/g, '').slice(0, 4);
                var ms = toEnDigits(m.value).replace(/\D/g, '').slice(0, 2);
                var ds = toEnDigits(d.value).replace(/\D/g, '').slice(0, 2);
                if (ys.length === 4 && ms && ds) {
                    hidden.value = ys + '/' + ms.padStart(2, '0') + '/' + ds.padStart(2, '0');
                }
            }
        }
    }

    function openModal(id) {
        var modal = document.getElementById(id);
        if (!modal) return;
        modal.classList.add('is-open');
        document.body.style.overflow = 'hidden';
        if (typeof window.initJalaliDateGroups === 'function') {
            window.initJalaliDateGroups(modal);
        }
    }

    function closeModal(id) {
        var modal = document.getElementById(id);
        if (!modal) return;
        modal.classList.remove('is-open');
        if (!document.querySelector('.rc-modal.is-open')) {
            document.body.style.overflow = '';
        }
    }

    document.querySelectorAll('[data-close-modal]').forEach(function (btn) {
        btn.addEventListener('click', function () {
            closeModal(btn.getAttribute('data-close-modal'));
        });
    });

    document.querySelectorAll('.rc-modal').forEach(function (modal) {
        modal.addEventListener('click', function (ev) {
            if (ev.target === modal) closeModal(modal.id);
        });
    });

    document.addEventListener('keydown', function (ev) {
        if (ev.key === 'Escape') {
            document.querySelectorAll('.rc-modal.is-open').forEach(function (m) {
                closeModal(m.id);
            });
        }
    });

    /* ── Period Header Actions ── */
    var periodSelector = document.getElementById('periodSelector');
    if (periodSelector) {
        periodSelector.addEventListener('change', function () {
            if (!periodSelector.value || !urls.dashboard) return;
            var u = new URL(urls.dashboard, window.location.origin);
            u.searchParams.set('period_id', periodSelector.value);
            if (activeTab) u.searchParams.set('tab', activeTab);
            window.location.href = u.toString();
        });
    }

    ['btnOpenCreatePeriod', 'btnEmptyCreatePeriod'].forEach(function (id) {
        var btn = document.getElementById(id);
        if (btn) {
            btn.addEventListener('click', function () {
                openModal('createPeriodModal');
            });
        }
    });

    var btnOpenEditPeriod = document.getElementById('btnOpenEditPeriod');
    if (btnOpenEditPeriod) {
        btnOpenEditPeriod.addEventListener('click', function () {
            var pList = state.periods || [];
            var activeP = null;
            for (var i = 0; i < pList.length; i++) {
                if (String(pList[i].id) === String(state.activePeriodId)) {
                    activeP = pList[i];
                    break;
                }
            }
            if (activeP) {
                if (activeP.period_start_jalali) {
                    syncJalaliGroupValue('edit_period_start', activeP.period_start_jalali);
                }
                if (activeP.period_end_jalali) {
                    syncJalaliGroupValue('edit_period_end', activeP.period_end_jalali);
                }
            }
            openModal('editPeriodModal');
        });
    }

    document.querySelectorAll('#btnOpenSectionMapping, [data-open-mapping]').forEach(function (btn) {
        btn.addEventListener('click', function () {
            openModal('sectionMappingModal');
        });
    });

    var createPeriodForm = document.getElementById('createPeriodForm');
    if (createPeriodForm) {
        createPeriodForm.addEventListener('submit', function (ev) {
            ev.preventDefault();
            if (!urls.periodCreate) return;
            flushJalaliGroupToHidden(createPeriodForm);
            var payload = {
                title: (document.getElementById('createTitle').value || '').trim(),
                period_start: toEnDigits(document.getElementById('create_period_start').value).trim(),
                period_end: toEnDigits(document.getElementById('create_period_end').value).trim(),
                cogs_report_id: document.getElementById('createCogsReport').value || null,
                previous_period_id: document.getElementById('createPrevPeriod').value || null,
                carry_over: Boolean(document.getElementById('createCarryOver').checked),
                notes: (document.getElementById('createNotes').value || '').trim()
            };
            if (!payload.title) {
                showToast('عنوان دوره را وارد کنید.', 'warn');
                return;
            }
            if (!payload.period_start || !payload.period_end) {
                showToast('تاریخ شروع و پایان دوره را به‌درستی وارد کنید.', 'warn');
                return;
            }
            var submitBtn = document.getElementById('btnSubmitCreatePeriod');
            if (submitBtn) submitBtn.disabled = true;
            apiFetch(urls.periodCreate, {
                method: 'POST',
                body: JSON.stringify(payload)
            }).then(function (data) {
                showToast('دوره جدید با موفقیت ایجاد شد.', 'ok');
                var u = new URL(urls.dashboard || window.location.href, window.location.origin);
                if (data.period && data.period.id) u.searchParams.set('period_id', data.period.id);
                else if (data.period_id) u.searchParams.set('period_id', data.period_id);
                window.location.href = u.toString();
            }).catch(function (err) {
                showToast(err.message, 'danger');
            }).finally(function () {
                if (submitBtn) submitBtn.disabled = false;
            });
        });
    }

    var editPeriodForm = document.getElementById('editPeriodForm');
    if (editPeriodForm) {
        editPeriodForm.addEventListener('submit', function (ev) {
            ev.preventDefault();
            if (!urls.periodUpdate) return;
            flushJalaliGroupToHidden(editPeriodForm);
            var payload = {
                title: (document.getElementById('editTitle').value || '').trim(),
                period_start: toEnDigits(document.getElementById('edit_period_start').value).trim(),
                period_end: toEnDigits(document.getElementById('edit_period_end').value).trim(),
                cogs_report_id: document.getElementById('editCogsReport').value || null,
                previous_period_id: document.getElementById('editPrevPeriod').value || null,
                notes: (document.getElementById('editNotes').value || '').trim()
            };
            if (!payload.title || !payload.period_start || !payload.period_end) {
                showToast('عنوان و تاریخ‌های شروع و پایان الزامی هستند.', 'warn');
                return;
            }
            var submitBtn = document.getElementById('btnSubmitEditPeriod');
            if (submitBtn) submitBtn.disabled = true;
            apiFetch(urls.periodUpdate, {
                method: 'POST',
                body: JSON.stringify(payload)
            }).then(function () {
                showToast('تغییرات دوره ذخیره شد.', 'ok');
                window.location.reload();
            }).catch(function (err) {
                showToast(err.message, 'danger');
            }).finally(function () {
                if (submitBtn) submitBtn.disabled = false;
            });
        });
    }

    var btnCarryOver = document.getElementById('btnCarryOver');
    if (btnCarryOver) {
        btnCarryOver.addEventListener('click', function () {
            if (!urls.periodUpdate || isFinalized) return;
            var repPeriod = (state.report && state.report.period) ? state.report.period : {};
            var prevId = repPeriod.previous_period_id || null;
            if (!prevId) {
                showToast('ابتدا در بخش «ویرایش / اتصال فروش منو»، دوره قبلی را انتخاب کنید.', 'warn');
                openModal('editPeriodModal');
                return;
            }
            if (!window.confirm('موجودی آخر دوره قبلی جایگزین موجودی اول این دوره شود؟')) return;
            btnCarryOver.disabled = true;
            apiFetch(urls.periodUpdate, {
                method: 'POST',
                body: JSON.stringify({ carry_over: true, previous_period_id: prevId })
            }).then(function (data) {
                var cnt = data.carried_count != null ? (' (' + data.carried_count + ' ردیف)') : '';
                showToast('موجودی اول دوره با موفقیت منتقل شد' + cnt + '.', 'ok');
                window.location.reload();
            }).catch(function (err) {
                showToast(err.message, 'danger');
            }).finally(function () {
                btnCarryOver.disabled = false;
            });
        });
    }

    var btnFinalize = document.getElementById('btnFinalizePeriod');
    if (btnFinalize) {
        btnFinalize.addEventListener('click', function () {
            if (!urls.periodFinalize || isFinalized) return;
            if (!window.confirm('آیا از نهایی‌سازی این دوره اطمینان دارید؟ پس از نهایی‌سازی امکان ویرایش شمارش‌ها وجود نخواهد داشت.')) {
                return;
            }
            btnFinalize.disabled = true;
            apiFetch(urls.periodFinalize, {
                method: 'POST',
                body: JSON.stringify({})
            }).then(function () {
                showToast('دوره نهایی شد.', 'ok');
                window.location.reload();
            }).catch(function (err) {
                showToast(err.message, 'danger');
                btnFinalize.disabled = false;
            });
        });
    }

    var btnDelete = document.getElementById('btnDeletePeriod');
    if (btnDelete) {
        btnDelete.addEventListener('click', function () {
            if (!urls.periodDelete || isFinalized) return;
            if (!window.confirm('این پیش‌نویس و تمام شمارش‌های ثبت‌شده آن حذف شوند؟')) return;
            btnDelete.disabled = true;
            apiFetch(urls.periodDelete, {
                method: 'POST',
                body: JSON.stringify({})
            }).then(function () {
                window.location.href = urls.dashboard || window.location.pathname;
            }).catch(function (err) {
                showToast(err.message, 'danger');
                btnDelete.disabled = false;
            });
        });
    }

    var btnSaveMappings = document.getElementById('btnSaveSectionMappings');
    if (btnSaveMappings) {
        btnSaveMappings.addEventListener('click', function () {
            var selects = document.querySelectorAll('.rc-mapping-select');
            var mappings = [];
            selects.forEach(function (sel) {
                var secId = Number(sel.getAttribute('data-menu-section-id'));
                mappings.push({
                    section_id: secId,
                    menu_section_id: secId,
                    department_id: sel.value ? Number(sel.value) : null
                });
            });
            if (!mappings.length) {
                closeModal('sectionMappingModal');
                return;
            }
            btnSaveMappings.disabled = true;
            if (urls.periodUpdate && state.activePeriodId) {
                apiFetch(urls.periodUpdate, {
                    method: 'POST',
                    body: JSON.stringify({ section_mappings: mappings })
                }).then(function () {
                    showToast('نگاشت بخش‌های منو به سکشن‌ها ذخیره شد.', 'ok');
                    window.location.reload();
                }).catch(function (err) {
                    showToast(err.message, 'danger');
                }).finally(function () {
                    btnSaveMappings.disabled = false;
                });
            } else if (urls.sectionSave) {
                Promise.all(mappings.map(function (m) {
                    return apiFetch(urls.sectionSave, {
                        method: 'POST',
                        body: JSON.stringify({
                            section_id: m.section_id,
                            department_id: m.department_id
                        })
                    });
                })).then(function () {
                    showToast('نگاشت بخش‌های منو به سکشن‌ها ذخیره شد.', 'ok');
                    window.location.reload();
                }).catch(function (err) {
                    showToast(err.message, 'danger');
                }).finally(function () {
                    btnSaveMappings.disabled = false;
                });
            } else {
                showToast('برای ذخیره نگاشت، ابتدا یک دوره ایجاد کنید.', 'warn');
                btnSaveMappings.disabled = false;
            }
        });
    }

    /* ── Tab Switching ── */
    function switchTab(tabName) {
        activeTab = tabName || 'report';
        document.querySelectorAll('.rc-tab-btn').forEach(function (btn) {
            var match = btn.getAttribute('data-tab-target') === activeTab;
            btn.classList.toggle('is-active', match);
            btn.setAttribute('aria-selected', match ? 'true' : 'false');
        });
        document.querySelectorAll('.rc-tab-panel').forEach(function (panel) {
            panel.classList.toggle('is-active', panel.id === 'tab-' + activeTab);
        });
        try {
            var u = new URL(window.location.href);
            u.searchParams.set('tab', activeTab);
            window.history.replaceState(null, '', u.toString());
        } catch (e) {}

        if (activeTab === 'report') {
            renderCharts();
        } else if (activeTab === 'sections') {
            loadSectionCounts();
        } else if (activeTab === 'warehouses') {
            loadWarehouseCounts();
        }
    }

    document.querySelectorAll('.rc-tab-btn').forEach(function (btn) {
        btn.addEventListener('click', function () {
            switchTab(btn.getAttribute('data-tab-target'));
        });
    });

    /* ── Tab 1: View Switch, Live Search, Charts & Drill-Down ── */
    var viewModeSwitch = document.getElementById('viewModeSwitch');
    var viewCafeAll = document.getElementById('viewCafeAll');
    var viewBySection = document.getElementById('viewBySection');
    if (viewModeSwitch) {
        viewModeSwitch.querySelectorAll('[data-view-mode]').forEach(function (btn) {
            btn.addEventListener('click', function () {
                viewModeSwitch.querySelectorAll('[data-view-mode]').forEach(function (b) {
                    b.classList.toggle('is-active', b === btn);
                });
                var mode = btn.getAttribute('data-view-mode');
                if (viewCafeAll) viewCafeAll.style.display = mode === 'cafe' ? '' : 'none';
                if (viewBySection) viewBySection.style.display = mode === 'sections' ? '' : 'none';
            });
        });
    }

    var filterSearchInput = document.getElementById('filterSearch');
    var filterOnlyRecipe = document.getElementById('filterOnlyRecipe');
    function applyLiveReportFilter() {
        var q = filterSearchInput ? toEnDigits(filterSearchInput.value).trim().toLowerCase() : '';
        var onlyRecipe = Boolean(filterOnlyRecipe && filterOnlyRecipe.checked);
        var visibleCount = 0;
        document.querySelectorAll('#cafeItemsTbody tr.rc-item-row').forEach(function (tr) {
            var hay = (tr.getAttribute('data-search') || '').toLowerCase();
            var isNonRec = tr.getAttribute('data-non-recipe') === '1';
            var ok = (!q || hay.indexOf(q) !== -1) && (!onlyRecipe || !isNonRec);
            tr.style.display = ok ? '' : 'none';
            if (ok) visibleCount++;
        });
        var badge = document.getElementById('cafeItemsCountBadge');
        if (badge && document.querySelectorAll('#cafeItemsTbody tr.rc-item-row').length) {
            badge.textContent = visibleCount + ' کالا';
        }
        document.querySelectorAll('#viewBySection tr.rc-item-row').forEach(function (tr) {
            var hay = (tr.getAttribute('data-search') || '').toLowerCase();
            tr.style.display = (!q || hay.indexOf(q) !== -1) ? '' : 'none';
        });
    }
    if (filterSearchInput) {
        filterSearchInput.addEventListener('input', applyLiveReportFilter);
    }

    /* ── Chart.js Rendering ── */
    function renderCharts() {
        if (typeof Chart === 'undefined' || !state.report) return;
        var kpis = state.report.kpis || {};

        // 1) Consumption Breakdown Chart
        var bdCanvas = document.getElementById('consumptionBreakdownChart');
        if (bdCanvas) {
            if (breakdownChart) { breakdownChart.destroy(); breakdownChart = null; }
            var menuSales = toNum(kpis.menu_sales_cost);
            var recWaste = toNum(kpis.recorded_waste_cost);
            var directSales = toNum(kpis.direct_sales_cost);
            var otherUsage = toNum(kpis.other_usage_cost);
            var unexp = toNum(kpis.unexplained_variance_cost);

            var hasNegative = menuSales < 0 || recWaste < 0 || directSales < 0 || otherUsage < 0 || unexp < 0;
            var bdLabels = ['فروش منو', 'ضایعات ثبت‌شده', 'فروش مستقیم', 'سایر مصارف (پرسنلی/غیررسپی)', 'هدررفت نامشخص'];
            var bdValues = [menuSales, recWaste, directSales, otherUsage, unexp];
            var bdColors = ['#059669', '#D97706', '#0284C7', '#4F46E5', '#DC2626'];

            breakdownChart = new Chart(bdCanvas.getContext('2d'), {
                type: hasNegative ? 'bar' : 'doughnut',
                data: {
                    labels: bdLabels,
                    datasets: [{
                        label: 'مبلغ (ریال)',
                        data: bdValues,
                        backgroundColor: bdColors,
                        borderColor: hasNegative ? bdColors : '#FFFFFF',
                        borderWidth: hasNegative ? 1 : 2,
                        borderRadius: hasNegative ? 8 : 0
                    }]
                },
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    plugins: {
                        legend: {
                            display: !hasNegative,
                            position: 'bottom',
                            labels: {
                                font: { family: 'Vazir', size: 11 },
                                padding: 14,
                                usePointStyle: true
                            }
                        },
                        tooltip: {
                            backgroundColor: 'rgba(15, 23, 42, 0.92)',
                            titleFont: { family: 'Vazir', size: 12 },
                            bodyFont: { family: 'Vazir', size: 12 },
                            callbacks: {
                                label: function (ctx) {
                                    var val = hasNegative ? ctx.parsed.y : ctx.parsed;
                                    return ctx.label + ': ' + fmtMoney(val) + ' ریال';
                                }
                            }
                        }
                    },
                    scales: hasNegative ? {
                        x: { ticks: { font: { family: 'Vazir', size: 10 } }, grid: { display: false } },
                        y: {
                            ticks: {
                                font: { family: 'Vazir', size: 10 },
                                callback: function (v) { return fmtMoney(v); }
                            }
                        }
                    } : {}
                }
            });
        }

        // 2) Per-Section Comparison Bar Chart
        var secCanvas = document.getElementById('sectionComparisonChart');
        if (secCanvas) {
            if (sectionChart) { sectionChart.destroy(); sectionChart = null; }
            var sections = state.report.sections || [];
            var secLabels = sections.map(function (s) { return s.department_name || '—'; });
            var secActual = sections.map(function (s) { return toNum(s.summary && s.summary.actual_usage_cost); });
            var secMenu = sections.map(function (s) { return toNum(s.summary && s.summary.menu_sales_cost); });
            var secWaste = sections.map(function (s) { return toNum(s.summary && s.summary.recorded_waste_cost); });
            var secVar = sections.map(function (s) { return toNum(s.summary && s.summary.variance_cost); });

            sectionChart = new Chart(secCanvas.getContext('2d'), {
                type: 'bar',
                data: {
                    labels: secLabels.length ? secLabels : ['بدون سکشن'],
                    datasets: [
                        { label: 'مصرف واقعی', data: secActual, backgroundColor: '#8B5CF6', borderRadius: 6 },
                        { label: 'فروش منو', data: secMenu, backgroundColor: '#059669', borderRadius: 6 },
                        { label: 'ضایعات ثبت‌شده', data: secWaste, backgroundColor: '#D97706', borderRadius: 6 },
                        { label: 'مغایرت سکشن', data: secVar, backgroundColor: '#DC2626', borderRadius: 6 }
                    ]
                },
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    plugins: {
                        legend: {
                            position: 'bottom',
                            labels: {
                                font: { family: 'Vazir', size: 11 },
                                padding: 12,
                                usePointStyle: true
                            }
                        },
                        tooltip: {
                            backgroundColor: 'rgba(15, 23, 42, 0.92)',
                            titleFont: { family: 'Vazir', size: 12 },
                            bodyFont: { family: 'Vazir', size: 12 },
                            callbacks: {
                                label: function (ctx) {
                                    return ctx.dataset.label + ': ' + fmtMoney(ctx.parsed.y) + ' ریال';
                                }
                            }
                        }
                    },
                    scales: {
                        x: {
                            grid: { display: false },
                            ticks: { font: { family: 'Vazir', size: 11 } }
                        },
                        y: {
                            grid: { color: 'rgba(148, 163, 184, 0.18)' },
                            ticks: {
                                font: { family: 'Vazir', size: 10 },
                                callback: function (v) { return fmtMoney(v); }
                            }
                        }
                    }
                }
            });
        }
    }

    /* ── Drill-down Modal for Cafe Items ── */
    function findCafeItem(productId) {
        var items = (state.report && state.report.cafe_items) ? state.report.cafe_items : [];
        for (var i = 0; i < items.length; i++) {
            if (String(items[i].product_id) === String(productId)) return items[i];
        }
        return null;
    }

    function openItemDetailModal(productId) {
        var item = findCafeItem(productId);
        if (!item) return;

        var titleEl = document.getElementById('itemDetailTitle');
        var subEl = document.getElementById('itemDetailSubtitle');
        var bodyEl = document.getElementById('itemDetailBody');
        if (titleEl) titleEl.textContent = item.product_name || 'جزئیات کالا';
        if (subEl) {
            subEl.textContent = (item.category_name || 'بدون دسته‌بندی') +
                ' · واحد پایه: ' + (item.unit || '—') +
                (item.has_price ? (' · فی واحد: ' + fmtMoney(item.unit_price) + ' ریال') : ' · بدون قیمت ثبت‌شده');
        }

        var html = '';
        if (item.unit_mismatch && item.mismatch_warnings && item.mismatch_warnings.length) {
            html += '<div class="rc-banner is-danger"><i class="fas fa-triangle-exclamation"></i><div class="rc-banner-body"><strong>هشدار ناسازگاری واحد:</strong> ' +
                esc(item.mismatch_warnings.join(' | ')) + '</div></div>';
        }

        html += '<div class="rc-detail-grid">' +
            '<div class="rc-detail-box"><span class="rc-detail-lbl">اول دوره کل</span><div class="rc-detail-val">' + fmtQty(item.opening_qty) + ' ' + esc(item.unit) + '</div><div class="rc-detail-sub">انبار: ' + fmtQty(item.warehouse_opening_qty) + ' · سکشن‌ها: ' + fmtQty(item.section_opening_qty) + '</div></div>' +
            '<div class="rc-detail-box"><span class="rc-detail-lbl">ورود به کافه / برگشت</span><div class="rc-detail-val">' + fmtQty(item.cafe_inflows_qty) + ' ' + esc(item.unit) + '</div><div class="rc-detail-sub">برگشت به تأمین‌کننده: ' + fmtQty(item.supplier_returns_qty) + ' (' + fmtMoney(item.supplier_returns_cost) + ' ریال)</div></div>' +
            '<div class="rc-detail-box"><span class="rc-detail-lbl">آخر دوره کل</span><div class="rc-detail-val">' + fmtQty(item.closing_qty) + ' ' + esc(item.unit) + '</div><div class="rc-detail-sub">انبار: ' + fmtQty(item.warehouse_closing_qty) + ' · سکشن‌ها: ' + fmtQty(item.section_closing_qty) + '</div></div>' +
            '<div class="rc-detail-box"><span class="rc-detail-lbl">مصرف واقعی</span><div class="rc-detail-val">' + fmtQty(item.actual_usage_qty) + ' ' + esc(item.unit) + '</div><div class="rc-detail-sub">' + fmtMoney(item.actual_usage_cost) + ' ریال</div></div>' +
            '<div class="rc-detail-box is-sales"><span class="rc-detail-lbl">فروش منو (رسپی)</span><div class="rc-detail-val">' + fmtQty(item.menu_sales_qty) + ' ' + esc(item.unit) + '</div><div class="rc-detail-sub">' + fmtMoney(item.menu_sales_cost) + ' ریال</div></div>' +
            '<div class="rc-detail-box is-waste"><span class="rc-detail-lbl">ضایعات ثبت‌شده</span><div class="rc-detail-val">' + fmtQty(item.recorded_waste_qty) + ' ' + esc(item.unit) + '</div><div class="rc-detail-sub">' + fmtMoney(item.recorded_waste_cost) + ' ریال</div></div>' +
            '<div class="rc-detail-box"><span class="rc-detail-lbl">سایر مصارف / فروش مستقیم</span><div class="rc-detail-val">' + fmtQty(item.other_usage_qty) + ' ' + esc(item.unit) + '</div><div class="rc-detail-sub">فروش مستقیم: ' + fmtQty(item.direct_sales_qty) + ' (' + fmtMoney(item.other_usage_cost) + ' ریال)</div></div>' +
            '<div class="rc-detail-box is-unexplained"><span class="rc-detail-lbl">هدررفت نامشخص</span><div class="rc-detail-val">' + fmtQty(item.unexplained_variance_qty) + ' ' + esc(item.unit) + '</div><div class="rc-detail-sub">' + fmtMoney(item.unexplained_variance_cost) + ' ریال</div></div>' +
            '</div>';

        if (item.warehouse_variance_qty && toNum(item.warehouse_variance_qty) !== 0) {
            html += '<div class="rc-banner is-info"><i class="fas fa-warehouse"></i><div class="rc-banner-body"><strong>مغایرت انبارگردانی فیزیکی:</strong> سیستمی آخر دوره: ' +
                fmtQty(item.warehouse_system_closing_qty) + ' · فیزیکی: ' + fmtQty(item.warehouse_physical_closing_qty) +
                ' · اختلاف: ' + fmtQty(item.warehouse_variance_qty) + ' ' + esc(item.unit) + ' (' + fmtMoney(item.warehouse_variance_cost) + ' ریال)</div></div>';
        }

        // Prep sources breakdown
        var prepSources = item.prep_sources || [];
        html += '<div><h4 class="rc-detail-section-title"><i class="fas fa-blender"></i> سهم نیمه‌آماده‌ها در شمارش اول و آخر دوره</h4>';
        if (prepSources.length) {
            html += '<div class="rc-table-scroll"><table class="cogs-table"><thead><tr><th>نیمه‌آماده</th><th>مرحله</th><th>سکشن</th><th>مقدار شمارش</th><th>سهم بازشده ماده اولیه</th></tr></thead><tbody>';
            prepSources.forEach(function (ps) {
                var phaseLabel = ps.phase === 'closing' ? 'آخر دوره' : 'اول دوره';
                html += '<tr><td style="font-weight:700;">' + esc(ps.prep_item_name || ps.prep_name || ps.name || '—') + '</td>' +
                    '<td>' + esc(phaseLabel) + '</td>' +
                    '<td>' + esc(ps.department_name || '—') + '</td>' +
                    '<td>' + fmtQty(ps.prep_qty || ps.count_qty) + ' ' + esc(ps.prep_unit || ps.unit || '') + '</td>' +
                    '<td style="font-weight:700;">' + fmtQty(ps.raw_qty || ps.expanded_qty || ps.quantity) + ' ' + esc(item.unit) + '</td></tr>';
            });
            html += '</tbody></table></div>';
        } else {
            html += '<div class="rc-head-note">شمارش نیمه‌آماده‌ای برای این کالا باز نشده است.</div>';
        }
        html += '</div>';

        // Per-section breakdown
        var secBreakdown = item.section_breakdown || [];
        html += '<div><h4 class="rc-detail-section-title"><i class="fas fa-layer-group"></i> تفکیک به ازای هر سکشن</h4>';
        if (secBreakdown.length) {
            html += '<div class="rc-table-scroll"><table class="cogs-table"><thead><tr><th>سکشن</th><th>اول دوره</th><th>تحویل</th><th>آخر دوره</th><th>مصرف واقعی</th><th>فروش منو</th><th>ضایعات</th><th>سایر</th><th>مغایرت</th></tr></thead><tbody>';
            secBreakdown.forEach(function (sb) {
                html += '<tr><td style="font-weight:700;">' + esc(sb.department_name || '—') + '</td>' +
                    '<td>' + fmtQty(sb.opening_qty) + '</td>' +
                    '<td>' + fmtQty(sb.inflows_qty) + '</td>' +
                    '<td>' + fmtQty(sb.closing_qty) + '</td>' +
                    '<td style="font-weight:700;">' + fmtQty(sb.actual_section_usage_qty) + '</td>' +
                    '<td>' + fmtQty(sb.menu_sales_qty) + '</td>' +
                    '<td>' + fmtQty(sb.recorded_waste_qty) + '</td>' +
                    '<td>' + fmtQty(sb.other_usage_qty) + '</td>' +
                    '<td style="font-weight:700;">' + fmtQty(sb.section_variance_qty) + '</td></tr>';
            });
            html += '</tbody></table></div>';
        } else {
            html += '<div class="rc-head-note">تفکیک سکشنی برای این کالا ثبت نشده است.</div>';
        }
        html += '</div>';

        // Voucher details if available
        var vouchers = item.voucher_details || [];
        var vtLabels = {
            receipt: 'رسید ورود',
            issue: 'حواله خروج به بخش',
            direct_delivery: 'تحویل مستقیم به بخش',
            return: 'برگشت به انبار',
            waste: 'ضایعات',
            sale: 'فروش مستقیم',
            transfer: 'انتقال بین انبارها',
            in: 'ورود انبار',
            out: 'خروج انبار'
        };
        if (vouchers.length) {
            html += '<div><h4 class="rc-detail-section-title"><i class="fas fa-file-invoice"></i> حواله‌های مؤثر در دوره</h4>' +
                '<div class="rc-table-scroll"><table class="cogs-table"><thead><tr><th>شماره سند</th><th>نوع</th><th>تاریخ</th><th>سکشن / انبار</th><th>مقدار</th></tr></thead><tbody>';
            vouchers.forEach(function (vd) {
                var vLabel = vd.voucher_type_label || vtLabels[vd.voucher_type] || vd.voucher_type || '—';
                var vQty = (vd.qty !== null && vd.qty !== undefined) ? vd.qty : vd.quantity;
                html += '<tr><td style="font-weight:700;">' + esc(vd.voucher_number || '—') + '</td>' +
                    '<td>' + esc(vLabel) + '</td>' +
                    '<td>' + esc(vd.date_jalali || vd.date || '—') + '</td>' +
                    '<td>' + esc(vd.department_name || vd.warehouse_name || '—') + '</td>' +
                    '<td>' + fmtQty(vQty) + ' ' + esc(vd.unit || item.unit) + '</td></tr>';
            });
            html += '</tbody></table></div></div>';
        }

        if (bodyEl) bodyEl.innerHTML = html;
        openModal('itemDetailModal');
    }

    function bindReportRowClicks() {
        document.querySelectorAll('#cafeItemsTbody tr.rc-item-row, #viewBySection tr.rc-item-row').forEach(function (tr) {
            tr.addEventListener('click', function () {
                openItemDetailModal(tr.getAttribute('data-product-id'));
            });
        });
        document.querySelectorAll('.rc-detail-btn').forEach(function (btn) {
            btn.addEventListener('click', function (ev) {
                ev.stopPropagation();
                openItemDetailModal(btn.getAttribute('data-detail-product'));
            });
        });
    }

    /* ── Live Dashboard Refresh after AJAX Saves ── */
    function updateKpisAndReportUI(newReport) {
        if (!newReport) return;
        state.report = newReport;
        var k = newReport.kpis || {};
        var setText = function (id, val) {
            var el = document.getElementById(id);
            if (el) el.textContent = val;
        };
        var setHtml = function (id, html) {
            var el = document.getElementById(id);
            if (el) el.innerHTML = html;
        };

        setHtml('kpiActualUsageCost', fmtMoney(k.actual_usage_cost) + ' <span class="rc-kpi-unit">ریال</span>');
        setText('kpiTotalActualUsageHint', 'مجموع کل (شامل غیررسپی): ' + fmtMoney(k.total_actual_usage_cost) + ' ریال');
        setHtml('kpiMenuSalesCost', fmtMoney(k.menu_sales_cost) + ' <span class="rc-kpi-unit">ریال</span>');
        setText('kpiUnassignedHint', toNum(k.unassigned_menu_sales_cost) ? ('بدون سکشن: ' + fmtMoney(k.unassigned_menu_sales_cost) + ' ریال') : 'بر اساس فروش ثبت‌شده در گزارش COGS');
        setHtml('kpiRecordedWasteCost', fmtMoney(k.recorded_waste_cost) + ' <span class="rc-kpi-unit">ریال</span>');
        setHtml('kpiOtherUsageCost', fmtMoney(k.other_usage_cost) + ' <span class="rc-kpi-unit">ریال</span>');
        setText('kpiOtherUsageHint', 'پرسنلی: ' + fmtMoney(k.staff_usage_cost) + ' · غیررسپی: ' + fmtMoney(k.non_recipe_usage_cost) + ' · فروش مستقیم: ' + fmtMoney(k.direct_sales_cost));
        setHtml('kpiUnexplainedCost', fmtMoney(k.unexplained_variance_cost) + ' <span class="rc-kpi-unit">ریال</span>');
        setText('kpiUnexplainedPct', fmtQty(k.unexplained_variance_pct) + '٪ از مصرف واقعی');
        setHtml('kpiWarehouseVarianceCost', fmtMoney(k.warehouse_variance_cost) + ' <span class="rc-kpi-unit">ریال</span>');
        var modeText = k.warehouse_audit_mode === 'physical' ? 'شمارش فیزیکی (منفی=کسری، مثبت=مازاد)' : (k.warehouse_audit_mode === 'mixed' ? 'ترکیبی (سیستمی + فیزیکی)' : 'مبنای سیستمی (پیش‌فرض)');
        setText('kpiWarehouseAuditMode', modeText);

        // Update warning banners
        var warnWrap = document.getElementById('rcWarningsContainer');
        if (warnWrap) {
            var warnHtml = '';
            if (Array.isArray(newReport.unassigned_menu_sales) && newReport.unassigned_menu_sales.length) {
                warnHtml += '<div class="rc-banner is-warn"><i class="fas fa-diagram-project"></i>' +
                    '<div class="rc-banner-body"><strong>بخش‌های منوی بدون سکشن مرتبط:</strong> ' +
                    '<span>' + newReport.unassigned_menu_sales.length + ' ردیف فروش منو به هیچ سکشنی نگاشت نشده‌اند و در سطح کل کافه با برچسب «بدون سکشن» محاسبه شده‌اند.</span></div>' +
                    '<button type="button" class="cg-btn is-sm cg-btn-soft" data-open-mapping><i class="fas fa-link"></i> نگاشت سکشن‌ها</button></div>';
            }
            if (toNum(k.mismatch_count) > 0) {
                warnHtml += '<div class="rc-banner is-danger"><i class="fas fa-triangle-exclamation"></i>' +
                    '<div class="rc-banner-body"><strong>ناسازگاری واحد در ' + esc(k.mismatch_count) + ' کالا:</strong> ' +
                    '<span>واحد شمارش یا رسپی با واحد پایه کالا هم‌خوانی ندارد؛ ردیف‌های علامت‌گذاری‌شده را بررسی کنید.</span></div></div>';
            }
            (newReport.warnings || []).forEach(function (w) {
                warnHtml += '<div class="rc-banner is-info"><i class="fas fa-circle-info"></i><div class="rc-banner-body"><span>' + esc(w) + '</span></div></div>';
            });
            warnWrap.innerHTML = warnHtml;
            warnWrap.querySelectorAll('[data-open-mapping]').forEach(function (btn) {
                btn.addEventListener('click', function () { openModal('sectionMappingModal'); });
            });
        }

        // Re-render Cafe Items table tbody
        var tbody = document.getElementById('cafeItemsTbody');
        if (tbody && Array.isArray(newReport.cafe_items)) {
            if (!newReport.cafe_items.length) {
                tbody.innerHTML = '<tr><td colspan="11" class="cogs-empty"><i class="fas fa-inbox"></i>در این دوره هنوز داده‌ای برای نمایش یافت نشد.</td></tr>';
                setText('cafeItemsCountBadge', '0 کالا');
            } else {
                tbody.innerHTML = newReport.cafe_items.map(function (item) {
                    var badges = '';
                    if (item.is_non_recipe) badges += '<span class="rc-mini-badge is-non-recipe">غیررسپی</span>';
                    if (item.unit_mismatch) badges += '<span class="rc-mini-badge is-mismatch">ناسازگاری واحد</span>';
                    if (!item.has_price) badges += '<span class="rc-mini-badge is-muted">بدون قیمت</span>';
                    return '<tr class="rc-item-row" data-product-id="' + esc(item.product_id) + '" data-search="' + esc((item.product_name || '') + ' ' + (item.category_name || '')) + '" data-non-recipe="' + (item.is_non_recipe ? '1' : '0') + '">' +
                        '<td><div class="rc-item-name">' + esc(item.product_name) + '</div><div class="rc-item-meta"><span>' + esc(item.category_name || 'بدون دسته‌بندی') + '</span>' + badges + '</div></td>' +
                        '<td class="rc-unit-cell">' + esc(item.unit) + '</td>' +
                        '<td class="rc-num-cell"><div class="rc-qty">' + fmtQty(item.opening_qty) + '</div><div class="rc-cost">' + fmtMoney(item.opening_cost) + ' ریال</div></td>' +
                        '<td class="rc-num-cell"><div class="rc-qty">' + fmtQty(item.cafe_inflows_qty) + '</div><div class="rc-cost">برگشت: ' + fmtQty(item.supplier_returns_qty) + '</div></td>' +
                        '<td class="rc-num-cell"><div class="rc-qty">' + fmtQty(item.closing_qty) + '</div><div class="rc-cost">' + fmtMoney(item.closing_cost) + ' ریال</div></td>' +
                        '<td class="rc-num-cell"><div class="rc-qty">' + fmtQty(item.actual_usage_qty) + '</div><div class="rc-cost">' + fmtMoney(item.actual_usage_cost) + ' ریال</div></td>' +
                        '<td class="rc-num-cell is-sales"><div class="rc-qty">' + fmtQty(item.menu_sales_qty) + '</div><div class="rc-cost">' + fmtMoney(item.menu_sales_cost) + ' ریال</div></td>' +
                        '<td class="rc-num-cell is-waste"><div class="rc-qty">' + fmtQty(item.recorded_waste_qty) + '</div><div class="rc-cost">' + fmtMoney(item.recorded_waste_cost) + ' ریال</div></td>' +
                        '<td class="rc-num-cell is-other"><div class="rc-qty">' + fmtQty(item.other_usage_qty) + '</div><div class="rc-cost">' + fmtMoney(item.other_usage_cost) + ' ریال</div></td>' +
                        '<td class="rc-num-cell is-unexplained"><div class="rc-qty">' + fmtQty(item.unexplained_variance_qty) + '</div><div class="rc-cost">' + fmtMoney(item.unexplained_variance_cost) + ' ریال</div></td>' +
                        '<td><button type="button" class="btn-edit rc-detail-btn" data-detail-product="' + esc(item.product_id) + '"><i class="fas fa-magnifying-glass-chart"></i><span>جزئیات</span></button></td>' +
                        '</tr>';
                }).join('');
            }
        }

        // Re-render By-Section view
        var secWrap = document.getElementById('viewBySection');
        if (secWrap && Array.isArray(newReport.sections)) {
            if (!newReport.sections.length) {
                secWrap.innerHTML = '<div class="cg-card"><div class="cogs-empty"><i class="fas fa-layer-group"></i>سکشنی برای نمایش وجود ندارد.</div></div>';
            } else {
                secWrap.innerHTML = newReport.sections.map(function (sec) {
                    var sum = sec.summary || {};
                    var typeBadge = sec.is_recipe_department
                        ? '<span class="rc-badge is-info">سکشن منویی</span>'
                        : '<span class="rc-badge is-other">غیرمنویی / پرسنلی</span>';
                    var rowsHtml = (sec.items && sec.items.length)
                        ? sec.items.map(function (it) {
                            var itBadges = '';
                            if (it.is_non_recipe) itBadges += '<span class="rc-mini-badge is-non-recipe">غیررسپی</span>';
                            if (it.unit_mismatch) itBadges += '<span class="rc-mini-badge is-mismatch">ناسازگاری واحد</span>';
                            return '<tr class="rc-item-row" data-product-id="' + esc(it.product_id) + '" data-search="' + esc((it.product_name || '') + ' ' + (it.category_name || '')) + '">' +
                                '<td><div class="rc-item-name">' + esc(it.product_name) + '</div><div class="rc-item-meta"><span>' + esc(it.category_name || 'بدون دسته‌بندی') + '</span>' + itBadges + '</div></td>' +
                                '<td>' + esc(it.unit) + '</td>' +
                                '<td class="rc-num-cell"><div class="rc-qty">' + fmtQty(it.opening_qty) + '</div><div class="rc-cost">خام: ' + fmtQty(it.raw_opening_qty) + ' · نیمه: ' + fmtQty(it.prep_opening_qty) + '</div></td>' +
                                '<td class="rc-num-cell"><div class="rc-qty">' + fmtQty(it.inflows_qty) + '</div><div class="rc-cost">' + fmtMoney(it.inflows_cost) + ' ریال</div></td>' +
                                '<td class="rc-num-cell"><div class="rc-qty">' + fmtQty(it.closing_qty) + '</div><div class="rc-cost">خام: ' + fmtQty(it.raw_closing_qty) + ' · نیمه: ' + fmtQty(it.prep_closing_qty) + '</div></td>' +
                                '<td class="rc-num-cell"><div class="rc-qty">' + fmtQty(it.actual_section_usage_qty) + '</div><div class="rc-cost">' + fmtMoney(it.actual_section_usage_cost) + ' ریال</div></td>' +
                                '<td class="rc-num-cell is-sales"><div class="rc-qty">' + fmtQty(it.menu_sales_qty) + '</div><div class="rc-cost">' + fmtMoney(it.menu_sales_cost) + ' ریال</div></td>' +
                                '<td class="rc-num-cell is-waste"><div class="rc-qty">' + fmtQty(it.recorded_waste_qty) + '</div><div class="rc-cost">' + fmtMoney(it.recorded_waste_cost) + ' ریال</div></td>' +
                                '<td class="rc-num-cell is-other"><div class="rc-qty">' + fmtQty(it.other_usage_qty) + '</div><div class="rc-cost">' + fmtMoney(it.other_usage_cost) + ' ریال</div></td>' +
                                '<td class="rc-num-cell is-unexplained"><div class="rc-qty">' + fmtQty(it.section_variance_qty) + '</div><div class="rc-cost">' + fmtMoney(it.section_variance_cost) + ' ریال</div></td>' +
                                '</tr>';
                        }).join('')
                        : '<tr><td colspan="10" class="cogs-empty">برای این سکشن حرکتی ثبت نشده است.</td></tr>';
                    return '<article class="cg-card rc-section-card" data-section-id="' + esc(sec.department_id) + '">' +
                        '<div class="cg-card-head"><div style="display:flex; align-items:center; gap:0.55rem; flex-wrap:wrap;">' +
                        '<h3><i class="fas fa-store-alt"></i> ' + esc(sec.department_name) + '</h3>' + typeBadge + '</div>' +
                        '<div class="rc-sec-summary-pills">' +
                        '<span class="rc-sec-pill">مصرف واقعی: <b>' + fmtMoney(sum.actual_usage_cost) + '</b> ریال</span>' +
                        '<span class="rc-sec-pill is-sales">فروش منو: <b>' + fmtMoney(sum.menu_sales_cost) + '</b> ریال</span>' +
                        '<span class="rc-sec-pill is-waste">ضایعات: <b>' + fmtMoney(sum.recorded_waste_cost) + '</b> ریال</span>' +
                        '<span class="rc-sec-pill is-other">سایر مصارف: <b>' + fmtMoney(sum.other_usage_cost) + '</b> ریال</span>' +
                        '<span class="rc-sec-pill is-unexplained">مغایرت سکشن: <b>' + fmtMoney(sum.variance_cost) + '</b> ریال</span>' +
                        '</div></div>' +
                        '<div class="rc-table-scroll"><table class="cogs-table rc-report-table"><thead><tr>' +
                        '<th>کالا</th><th>واحد</th><th>اول دوره (خام / نیمه‌آماده)</th><th>تحویل به سکشن</th><th>آخر دوره (خام / نیمه‌آماده)</th>' +
                        '<th>مصرف واقعی سکشن</th><th>فروش منو</th><th>ضایعات</th><th>سایر مصارف</th><th>مغایرت سکشن</th>' +
                        '</tr></thead><tbody>' + rowsHtml + '</tbody></table></div></article>';
                }).join('');
            }
        }
        bindReportRowClicks();
        applyLiveReportFilter();
        renderCharts();
    }

    function refreshDashboardReport() {
        if (!urls.dashboard || !state.activePeriodId) return Promise.resolve();
        var u = new URL(urls.dashboard, window.location.origin);
        u.searchParams.set('period_id', state.activePeriodId);
        u.searchParams.set('format', 'json');
        var f = state.filters || {};
        if (f.section_id !== null && f.section_id !== undefined && f.section_id !== '') {
            u.searchParams.set('section_id', f.section_id);
        }
        if (f.category_id !== null && f.category_id !== undefined && f.category_id !== '') {
            u.searchParams.set('category_id', f.category_id);
        }
        if (f.search) {
            u.searchParams.set('search', f.search);
        }
        if (f.only_recipe_items) {
            u.searchParams.set('only_recipe_items', '1');
        }
        return apiFetch(u.toString(), { method: 'GET' })
            .then(function (data) {
                var rep = data.report || (data.data && data.data.report) || data;
                if (rep && rep.kpis) {
                    updateKpisAndReportUI(rep);
                }
            })
            .catch(function (err) {
                console.warn('Could not refresh report JSON:', err);
            });
    }

    /* ── Tab 2: Section Inventory Counts (Products + Prep Items) ── */
    function getSectionCountKey(type, id) {
        return type + ':' + String(id);
    }

    function buildUnitOptions(defaultUnit, smallestUnit) {
        var opts = [];
        if (defaultUnit) opts.push(defaultUnit);
        if (smallestUnit && smallestUnit !== defaultUnit) opts.push(smallestUnit);
        if (!opts.length) opts.push('عدد');
        return opts;
    }

    function renderSectionCountsTables() {
        var prodTbody = document.getElementById('secProductsTbody');
        var prepTbody = document.getElementById('secPrepTbody');
        var prodGroup = document.getElementById('sectionProductsGroup');
        var prepGroup = document.getElementById('sectionPrepGroup');
        if (!prodTbody || !prepTbody) return;

        if (prodGroup) prodGroup.style.display = (sectionKind === 'all' || sectionKind === 'product') ? '' : 'none';
        if (prepGroup) prepGroup.style.display = (sectionKind === 'all' || sectionKind === 'prep') ? '' : 'none';

        var searchQ = '';
        var searchEl = document.getElementById('sectionCountSearch');
        if (searchEl) searchQ = toEnDigits(searchEl.value).trim().toLowerCase();

        var products = state.products || [];
        var visibleProds = 0;
        var prodHtml = '';
        products.forEach(function (p) {
            var name = p.name || '';
            var cat = p.category_name || 'بدون دسته‌بندی';
            if (searchQ && (name + ' ' + cat).toLowerCase().indexOf(searchQ) === -1) return;
            visibleProds++;
            var key = getSectionCountKey('product', p.id);
            var saved = sectionSavedMap[key] || null;
            var qtyVal = saved && saved.quantity != null ? toEnDigits(saved.quantity) : '';
            var baseUnit = p.unit_name || p.unit || p.smallest_unit || '';
            var smallUnit = p.smallest_unit || '';
            var unitVal = (saved && saved.unit) ? saved.unit : baseUnit;
            var unitsList = buildUnitOptions(baseUnit, smallUnit);
            if (unitVal && unitsList.indexOf(unitVal) === -1) unitsList.unshift(unitVal);
            var sourceBadge = saved
                ? (saved.source === 'carried_over'
                    ? '<span class="rc-mini-badge is-carried">انتقال از دوره قبل</span>'
                    : '<span class="rc-mini-badge is-info">ثبت‌شده</span>')
                : '<span class="rc-mini-badge is-muted">ثبت‌نشده</span>';
            var notesVal = saved && saved.notes ? saved.notes : '';

            prodHtml += '<tr data-count-type="product" data-item-id="' + esc(p.id) + '" data-had-saved="' + (saved ? '1' : '0') + '">' +
                '<td data-label="نام کالا"><div class="rc-item-name">' + esc(name) + '</div></td>' +
                '<td data-label="دسته‌بندی">' + esc(cat) + '</td>' +
                '<td data-label="واحد شمارش"><select class="rc-unit-select"' + (isFinalized ? ' disabled' : '') + '>' +
                unitsList.map(function (u) {
                    return '<option value="' + esc(u) + '"' + (u === unitVal ? ' selected' : '') + '>' + esc(u) + '</option>';
                }).join('') +
                '</select></td>' +
                '<td data-label="مقدار شمارش"><input type="text" inputmode="decimal" class="rc-qty-input" placeholder="0" value="' + esc(qtyVal) + '"' + (isFinalized ? ' disabled' : '') + '></td>' +
                '<td data-label="منبع">' + sourceBadge + '</td>' +
                '<td data-label="یادداشت"><input type="text" class="rc-notes-input" placeholder="توضیح..." value="' + esc(notesVal) + '"' + (isFinalized ? ' disabled' : '') + '></td>' +
                '</tr>';
        });
        prodTbody.innerHTML = prodHtml || '<tr><td colspan="6" class="cogs-empty">کالایی یافت نشد.</td></tr>';
        var prodBadge = document.getElementById('secProdCountBadge');
        if (prodBadge) prodBadge.textContent = visibleProds + ' کالا';

        var preps = state.prepItems || [];
        var visiblePreps = 0;
        var prepHtml = '';
        preps.forEach(function (pr) {
            var name = pr.name || '';
            var secName = pr.section_name || 'آماده‌سازی';
            if (searchQ && (name + ' ' + secName).toLowerCase().indexOf(searchQ) === -1) return;
            visiblePreps++;
            var key = getSectionCountKey('prep', pr.id);
            var saved = sectionSavedMap[key] || null;
            var qtyVal = saved && saved.quantity != null ? toEnDigits(saved.quantity) : '';
            var outUnit = pr.unit || pr.out_unit || 'گرم';
            var unitVal = (saved && saved.unit) ? saved.unit : outUnit;
            var unitsList = [outUnit];
            if (unitVal && unitsList.indexOf(unitVal) === -1) unitsList.unshift(unitVal);
            var sourceBadge = saved
                ? (saved.source === 'carried_over'
                    ? '<span class="rc-mini-badge is-carried">انتقال از دوره قبل</span>'
                    : '<span class="rc-mini-badge is-info">ثبت‌شده</span>')
                : '<span class="rc-mini-badge is-muted">ثبت‌نشده</span>';
            var notesVal = saved && saved.notes ? saved.notes : '';

            prepHtml += '<tr data-count-type="prep" data-item-id="' + esc(pr.id) + '" data-had-saved="' + (saved ? '1' : '0') + '">' +
                '<td data-label="نام نیمه‌آماده"><div class="rc-item-name">' + esc(name) + ' <span class="rc-mini-badge is-prep">Prep</span></div></td>' +
                '<td data-label="بخش منو">' + esc(secName) + '</td>' +
                '<td data-label="واحد"><select class="rc-unit-select"' + (isFinalized ? ' disabled' : '') + '>' +
                unitsList.map(function (u) {
                    return '<option value="' + esc(u) + '"' + (u === unitVal ? ' selected' : '') + '>' + esc(u) + '</option>';
                }).join('') +
                '</select></td>' +
                '<td data-label="مقدار شمارش"><input type="text" inputmode="decimal" class="rc-qty-input" placeholder="0" value="' + esc(qtyVal) + '"' + (isFinalized ? ' disabled' : '') + '></td>' +
                '<td data-label="منبع">' + sourceBadge + '</td>' +
                '<td data-label="یادداشت"><input type="text" class="rc-notes-input" placeholder="توضیح..." value="' + esc(notesVal) + '"' + (isFinalized ? ' disabled' : '') + '></td>' +
                '</tr>';
        });
        prepTbody.innerHTML = prepHtml || '<tr><td colspan="6" class="cogs-empty">آیتم نیمه‌آماده‌ای تعریف نشده است.</td></tr>';
        var prepBadge = document.getElementById('secPrepCountBadge');
        if (prepBadge) prepBadge.textContent = visiblePreps + ' آیتم';
    }

    function loadSectionCounts() {
        var deptSel = document.getElementById('sectionCountDept');
        if (!deptSel || !deptSel.value || !urls.sectionCounts) {
            sectionSavedMap = {};
            renderSectionCountsTables();
            return;
        }
        var u = new URL(urls.sectionCounts, window.location.origin);
        u.searchParams.set('phase', sectionPhase);
        u.searchParams.set('department_id', deptSel.value);
        apiFetch(u.toString(), { method: 'GET' })
            .then(function (data) {
                sectionSavedMap = {};
                var rows = data.counts || [];
                rows.forEach(function (c) {
                    if (c.product_id) {
                        sectionSavedMap[getSectionCountKey('product', c.product_id)] = c;
                    } else if (c.prep_item_id) {
                        sectionSavedMap[getSectionCountKey('prep', c.prep_item_id)] = c;
                    }
                });
                renderSectionCountsTables();
            })
            .catch(function (err) {
                showToast('خطا در دریافت شمارش‌های سکشن: ' + err.message, 'danger');
                renderSectionCountsTables();
            });
    }

    var secPhaseSwitch = document.getElementById('sectionPhaseSwitch');
    if (secPhaseSwitch) {
        secPhaseSwitch.querySelectorAll('[data-phase]').forEach(function (btn) {
            btn.addEventListener('click', function () {
                secPhaseSwitch.querySelectorAll('[data-phase]').forEach(function (b) {
                    b.classList.toggle('is-active', b === btn);
                });
                sectionPhase = btn.getAttribute('data-phase');
                loadSectionCounts();
            });
        });
    }

    var secKindFilter = document.getElementById('sectionKindFilter');
    if (secKindFilter) {
        secKindFilter.querySelectorAll('[data-kind]').forEach(function (btn) {
            btn.addEventListener('click', function () {
                secKindFilter.querySelectorAll('[data-kind]').forEach(function (b) {
                    b.classList.toggle('is-active', b === btn);
                });
                sectionKind = btn.getAttribute('data-kind');
                renderSectionCountsTables();
            });
        });
    }

    var secDeptSelect = document.getElementById('sectionCountDept');
    if (secDeptSelect) {
        secDeptSelect.addEventListener('change', loadSectionCounts);
    }

    var secSearchInput = document.getElementById('sectionCountSearch');
    if (secSearchInput) {
        secSearchInput.addEventListener('input', renderSectionCountsTables);
    }

    var btnSaveSectionCounts = document.getElementById('btnSaveSectionCounts');
    if (btnSaveSectionCounts) {
        btnSaveSectionCounts.addEventListener('click', function () {
            if (isFinalized || !urls.sectionCounts) return;
            var deptId = secDeptSelect ? secDeptSelect.value : '';
            if (!deptId) {
                showToast('ابتدا یک سکشن را انتخاب کنید.', 'warn');
                return;
            }
            var counts = [];
            var invalid = false;
            document.querySelectorAll('#secProductsTbody tr[data-count-type], #secPrepTbody tr[data-count-type]').forEach(function (tr) {
                var cType = tr.getAttribute('data-count-type');
                var itemId = Number(tr.getAttribute('data-item-id'));
                var hadSaved = tr.getAttribute('data-had-saved') === '1';
                var qtyRaw = toEnDigits(tr.querySelector('.rc-qty-input').value).trim();
                var unitVal = tr.querySelector('.rc-unit-select').value;
                var notesVal = tr.querySelector('.rc-notes-input').value.trim();

                if (qtyRaw === '' && !hadSaved) return;
                var qNum = qtyRaw === '' ? null : Number(qtyRaw);
                if (qNum !== null && (!isFinite(qNum) || qNum < 0)) {
                    invalid = true;
                    return;
                }
                counts.push({
                    kind: cType === 'prep' ? 'prep' : 'raw',
                    item_type: cType,
                    product_id: cType === 'product' ? itemId : null,
                    prep_item_id: cType === 'prep' ? itemId : null,
                    quantity: qNum === null ? '' : String(qNum),
                    delete: qNum === null,
                    unit: unitVal,
                    notes: notesVal
                });
            });
            if (invalid) {
                showToast('مقادیر شمارش باید عدد غیرمنفی معتبر باشند.', 'danger');
                return;
            }
            btnSaveSectionCounts.disabled = true;
            apiFetch(urls.sectionCounts, {
                method: 'POST',
                body: JSON.stringify({
                    phase: sectionPhase,
                    department_id: Number(deptId),
                    counts: counts
                })
            }).then(function () {
                showToast('شمارش سکشن با موفقیت ذخیره شد.', 'ok');
                return Promise.all([loadSectionCounts(), refreshDashboardReport()]);
            }).catch(function (err) {
                showToast(err.message, 'danger');
            }).finally(function () {
                btnSaveSectionCounts.disabled = isFinalized;
            });
        });
    }

    /* ── Tab 3: Optional Warehouse Counts & Adjustment ── */
    function findWarehouseReportObj(whId) {
        var whList = (state.report && state.report.warehouses) ? state.report.warehouses : [];
        for (var i = 0; i < whList.length; i++) {
            if (String(whList[i].warehouse_id) === String(whId)) return whList[i];
        }
        return null;
    }

    function updateWarehouseHeaderUI() {
        var toggle = document.getElementById('whUsePhysicalToggle');
        var badge = document.getElementById('whModeStatusBadge');
        var help = document.getElementById('whModeHelpText');
        var btnAdj = document.getElementById('btnApplyWarehouseAdjust');
        var adjBadge = document.getElementById('whAdjVoucherBadge');
        var usePhys = Boolean(whSavedState.use_physical_count);
        var hasActiveAdj = Boolean(whSavedState.adjustment_voucher_id || whSavedState.adjustment_voucher_number);

        if (toggle) toggle.checked = usePhys;
        if (badge) {
            badge.textContent = usePhys ? 'شمارش فیزیکی فعال' : 'مبنای سیستمی';
            badge.className = 'rc-badge ' + (usePhys ? 'is-info' : 'is-neutral');
        }
        if (help) {
            help.textContent = usePhys
                ? 'شمارش فیزیکی واردشده مبنای محاسبه این انبار در این مرحله خواهد بود.'
                : 'در حالت سیستمی، موجودی تاریخی سیستم مبنای محاسبه است.';
        }
        if (btnAdj) {
            var showAdj = (whPhase === 'closing' && usePhys);
            btnAdj.style.display = showAdj ? '' : 'none';
            btnAdj.disabled = isFinalized || hasActiveAdj;
            btnAdj.title = hasActiveAdj ? 'برای این انبار در این دوره قبلاً حواله تعدیل فعال صادر شده است.' : '';
        }
        if (adjBadge) {
            if (whPhase === 'closing' && hasActiveAdj && whSavedState.adjustment_voucher_number) {
                adjBadge.style.display = '';
                adjBadge.innerHTML = '<i class="fas fa-check"></i> حواله تعدیل: ' + esc(whSavedState.adjustment_voucher_number);
            } else {
                adjBadge.style.display = 'none';
            }
        }
    }

    function unitFamilyJS(u) {
        var s = String(u || '').trim().toLowerCase().replace(/[\u200c\s_]/g, '').replace(/ي/g, 'ی').replace(/ك/g, 'ک');
        if (['کیلوگرم', 'کیلوگرام', 'کیلو', 'kg', 'kgs', 'kilogram'].indexOf(s) !== -1) return 'kg';
        if (['لیتر', 'لیتری', 'l', 'lt', 'ltr', 'liter', 'litre'].indexOf(s) !== -1) return 'liter';
        if (['گرم', 'گرمی', 'g', 'gr', 'gram'].indexOf(s) !== -1) return 'gram';
        if (['میل', 'میلیلیتر', 'سیسی', 'ml', 'cc', 'milliliter'].indexOf(s) !== -1) return 'mil';
        return null;
    }

    function convertWhQty(qty, fromUnit, toUnit) {
        var f1 = unitFamilyJS(fromUnit);
        var f2 = unitFamilyJS(toUnit);
        if ((f1 === 'kg' && f2 === 'gram') || (f1 === 'liter' && f2 === 'mil')) return qty * 1000;
        if ((f1 === 'gram' && f2 === 'kg') || (f1 === 'mil' && f2 === 'liter')) return qty * 0.001;
        return qty;
    }

    function recalcWhRowDiff(tr) {
        if (!tr) return;
        var sysQty = toNum(tr.getAttribute('data-system-qty'));
        var sysUnit = tr.getAttribute('data-sys-unit') || '';
        var unitSel = tr.querySelector('.rc-wh-unit');
        var physUnit = unitSel ? unitSel.value : (tr.getAttribute('data-unit') || sysUnit);
        tr.setAttribute('data-unit', physUnit);
        var unitPrice = toNum(tr.getAttribute('data-unit-price'));
        var inp = tr.querySelector('.rc-wh-phys-input');
        if (inp) {
            inp.placeholder = fmtQty(convertWhQty(sysQty, sysUnit, physUnit));
        }
        var raw = inp ? toEnDigits(inp.value).trim() : '';
        var qtyCell = tr.querySelector('.rc-wh-var-qty');
        var costCell = tr.querySelector('.rc-wh-var-cost');
        var usePhys = Boolean(whSavedState.use_physical_count);
        if (raw === '' || !usePhys) {
            qtyCell.className = 'rc-wh-var-qty rc-var-zero';
            costCell.className = 'rc-wh-var-cost rc-var-zero';
            qtyCell.textContent = '—';
            costCell.textContent = '—';
            return;
        }
        var diff = convertWhQty(toNum(raw), physUnit, sysUnit) - sysQty;
        var diffCost = diff * unitPrice;
        var cls = diff > 0 ? 'rc-var-pos' : (diff < 0 ? 'rc-var-neg' : 'rc-var-zero');
        qtyCell.className = 'rc-wh-var-qty ' + cls;
        costCell.className = 'rc-wh-var-cost ' + cls;
        qtyCell.textContent = fmtQty(diff);
        costCell.textContent = fmtMoney(diffCost) + ' ریال';
    }

    function renderWarehouseCountsTable() {
        var tbody = document.getElementById('whCountsTbody');
        var whSel = document.getElementById('whCountSelect');
        if (!tbody || !whSel) return;

        var whId = whSel.value;
        var whRep = findWarehouseReportObj(whId);
        var usePhys = Boolean(whSavedState.use_physical_count);
        var searchQ = '';
        var searchEl = document.getElementById('whCountSearch');
        if (searchEl) searchQ = toEnDigits(searchEl.value).trim().toLowerCase();

        var prodBootstrapMap = {};
        (state.products || []).forEach(function (p) {
            prodBootstrapMap[String(p.id)] = p;
        });

        // Build base items from report.warehouses[i].items, supplemented by state.products
        var rowsByProd = {};
        var orderedProdIds = [];
        if (whRep && Array.isArray(whRep.items)) {
            whRep.items.forEach(function (it) {
                var pid = String(it.product_id);
                var bp = prodBootstrapMap[pid] || null;
                var bpPrice = bp ? toNum(bp.unit_price != null ? bp.unit_price : bp.base_unit_price) : 0;
                rowsByProd[pid] = {
                    product_id: it.product_id,
                    product_name: it.product_name,
                    unit: it.unit || it.stock_unit || (bp && (bp.smallest_unit || bp.unit)) || '',
                    stock_unit: it.stock_unit || (bp && bp.unit) || it.unit || '',
                    smallest_unit: it.unit || (bp && bp.smallest_unit) || it.stock_unit || '',
                    unit_price: toNum(it.unit_price) || bpPrice,
                    system_qty: whPhase === 'closing' ? toNum(it.system_closing_qty) : toNum(it.system_opening_qty),
                    physical_qty: whPhase === 'closing' ? it.physical_closing_qty : it.physical_opening_qty
                };
                orderedProdIds.push(pid);
            });
        }
        (state.products || []).forEach(function (p) {
            var pid = String(p.id);
            if (!rowsByProd[pid]) {
                var stockU = p.unit_name || p.unit || p.smallest_unit || '';
                var smallU = p.smallest_unit || stockU;
                rowsByProd[pid] = {
                    product_id: p.id,
                    product_name: p.name,
                    unit: smallU,
                    stock_unit: stockU,
                    smallest_unit: smallU,
                    unit_price: toNum(p.unit_price != null ? p.unit_price : p.base_unit_price),
                    system_qty: 0,
                    physical_qty: null
                };
                orderedProdIds.push(pid);
            }
        });

        var html = '';
        orderedProdIds.forEach(function (pid) {
            var r = rowsByProd[pid];
            if (searchQ && (r.product_name || '').toLowerCase().indexOf(searchQ) === -1) return;
            var saved = whSavedState.itemsMap[pid] || null;
            var defaultStockUnit = r.stock_unit || r.unit;
            var physUnit = (saved && saved.unit) ? saved.unit : defaultStockUnit;
            var physVal = '';
            if (saved && saved.quantity != null) {
                physVal = toEnDigits(saved.quantity);
            } else if (r.physical_qty !== null && r.physical_qty !== undefined) {
                physVal = toEnDigits(convertWhQty(toNum(r.physical_qty), r.unit, physUnit));
            }
            var unitsList = buildUnitOptions(defaultStockUnit, r.smallest_unit || r.unit);
            if (physUnit && unitsList.indexOf(physUnit) === -1) unitsList.unshift(physUnit);
            var notesVal = (saved && saved.notes) ? saved.notes : '';
            var diff = physVal !== '' ? (convertWhQty(toNum(physVal), physUnit, r.unit) - r.system_qty) : 0;
            var diffCost = diff * r.unit_price;
            var diffCls = diff > 0 ? 'rc-var-pos' : (diff < 0 ? 'rc-var-neg' : 'rc-var-zero');
            var placeholderQty = convertWhQty(r.system_qty, r.unit, physUnit);

            html += '<tr data-wh-product-id="' + esc(r.product_id) + '" data-system-qty="' + esc(r.system_qty) + '" data-sys-unit="' + esc(r.unit) + '" data-unit-price="' + esc(r.unit_price) + '" data-unit="' + esc(physUnit) + '" data-had-saved="' + (saved ? '1' : '0') + '">' +
                '<td data-label="نام کالا"><div class="rc-item-name">' + esc(r.product_name) + '</div></td>' +
                '<td data-label="واحد"><select class="rc-unit-select rc-wh-unit"' + ((!usePhys || isFinalized) ? ' disabled' : '') + '>' +
                unitsList.map(function (u) {
                    return '<option value="' + esc(u) + '"' + (u === physUnit ? ' selected' : '') + '>' + esc(u) + '</option>';
                }).join('') +
                '</select></td>' +
                '<td data-label="موجودی سیستمی" class="rc-num-cell"><span class="rc-qty">' + fmtQty(r.system_qty) + ' ' + esc(r.unit) + '</span></td>' +
                '<td data-label="شمارش فیزیکی"><input type="text" inputmode="decimal" class="rc-qty-input rc-wh-phys-input" placeholder="' + fmtQty(placeholderQty) + '" value="' + esc(physVal) + '"' + ((!usePhys || isFinalized) ? ' disabled' : '') + '></td>' +
                '<td data-label="اختلاف (فیزیکی − سیستمی)" class="rc-wh-var-qty ' + diffCls + '">' + (physVal !== '' && usePhys ? fmtQty(diff) : '—') + '</td>' +
                '<td data-label="ارزش اختلاف" class="rc-wh-var-cost ' + diffCls + '">' + (physVal !== '' && usePhys ? fmtMoney(diffCost) + ' ریال' : '—') + '</td>' +
                '<td data-label="یادداشت"><input type="text" class="rc-notes-input" placeholder="توضیح..." value="' + esc(notesVal) + '"' + ((!usePhys || isFinalized) ? ' disabled' : '') + '></td>' +
                '</tr>';
        });

        tbody.innerHTML = html || '<tr><td colspan="7" class="cogs-empty">کالایی برای این انبار یافت نشد.</td></tr>';

        tbody.querySelectorAll('.rc-wh-phys-input').forEach(function (inp) {
            inp.addEventListener('input', function () {
                recalcWhRowDiff(inp.closest('tr'));
            });
        });
        tbody.querySelectorAll('.rc-wh-unit').forEach(function (sel) {
            sel.addEventListener('change', function () {
                recalcWhRowDiff(sel.closest('tr'));
            });
        });
    }

    function loadWarehouseCounts() {
        var whSel = document.getElementById('whCountSelect');
        if (!whSel || !whSel.value || !urls.warehouseCounts) {
            updateWarehouseHeaderUI();
            renderWarehouseCountsTable();
            return;
        }
        var whId = whSel.value;
        var whRep = findWarehouseReportObj(whId);
        var u = new URL(urls.warehouseCounts, window.location.origin);
        u.searchParams.set('phase', whPhase);
        u.searchParams.set('warehouse_id', whId);

        apiFetch(u.toString(), { method: 'GET' })
            .then(function (data) {
                var map = {};
                (data.counts || []).forEach(function (c) {
                    if (c.product_id) map[String(c.product_id)] = c;
                });
                var modeObj = null;
                var modes = data.modes || [];
                for (var i = 0; i < modes.length; i++) {
                    if (String(modes[i].warehouse_id) === String(whId) && modes[i].phase === whPhase) {
                        modeObj = modes[i];
                        break;
                    }
                }
                if (!modeObj && modes.length) modeObj = modes[0];
                var fallbackPhys = whRep ? (whPhase === 'closing' ? whRep.closing_mode === 'physical' : whRep.opening_mode === 'physical') : false;
                var adjId = null;
                var adjNum = '';
                if (whPhase === 'closing') {
                    if (modeObj) {
                        adjId = modeObj.adjustment_voucher_id || null;
                        adjNum = modeObj.adjustment_voucher_number || '';
                    } else {
                        adjId = data.adjustment_voucher_id || (whRep && whRep.adjustment_voucher_id) || null;
                        adjNum = data.adjustment_voucher_number || (whRep && whRep.adjustment_voucher_number) || '';
                    }
                }
                whSavedState = {
                    use_physical_count: modeObj ? Boolean(modeObj.use_physical_count) : (data.use_physical_count != null ? Boolean(data.use_physical_count) : fallbackPhys),
                    adjustment_voucher_id: adjId,
                    adjustment_voucher_number: adjNum,
                    itemsMap: map
                };
                updateWarehouseHeaderUI();
                renderWarehouseCountsTable();
            })
            .catch(function (err) {
                showToast('خطا در دریافت اطلاعات انبار: ' + err.message, 'danger');
                renderWarehouseCountsTable();
            });
    }

    var whPhaseSwitch = document.getElementById('whPhaseSwitch');
    if (whPhaseSwitch) {
        whPhaseSwitch.querySelectorAll('[data-phase]').forEach(function (btn) {
            btn.addEventListener('click', function () {
                whPhaseSwitch.querySelectorAll('[data-phase]').forEach(function (b) {
                    b.classList.toggle('is-active', b === btn);
                });
                whPhase = btn.getAttribute('data-phase');
                loadWarehouseCounts();
            });
        });
    }

    var whCountSelect = document.getElementById('whCountSelect');
    if (whCountSelect) {
        whCountSelect.addEventListener('change', loadWarehouseCounts);
    }

    var whUsePhysicalToggle = document.getElementById('whUsePhysicalToggle');
    if (whUsePhysicalToggle) {
        whUsePhysicalToggle.addEventListener('change', function () {
            whSavedState.use_physical_count = Boolean(whUsePhysicalToggle.checked);
            updateWarehouseHeaderUI();
            renderWarehouseCountsTable();
        });
    }

    var whCountSearch = document.getElementById('whCountSearch');
    if (whCountSearch) {
        whCountSearch.addEventListener('input', renderWarehouseCountsTable);
    }

    var btnSaveWarehouseCounts = document.getElementById('btnSaveWarehouseCounts');
    if (btnSaveWarehouseCounts) {
        btnSaveWarehouseCounts.addEventListener('click', function () {
            if (isFinalized || !urls.warehouseCounts || !whCountSelect || !whCountSelect.value) return;
            var usePhys = Boolean(whUsePhysicalToggle && whUsePhysicalToggle.checked);
            var counts = [];
            var invalid = false;
            if (usePhys) {
                document.querySelectorAll('#whCountsTbody tr[data-wh-product-id]').forEach(function (tr) {
                    var pid = Number(tr.getAttribute('data-wh-product-id'));
                    var hadSaved = tr.getAttribute('data-had-saved') === '1';
                    var unitSel = tr.querySelector('.rc-wh-unit');
                    var unitVal = unitSel ? unitSel.value : (tr.getAttribute('data-unit') || '');
                    var raw = toEnDigits(tr.querySelector('.rc-wh-phys-input').value).trim();
                    var notes = tr.querySelector('.rc-notes-input').value.trim();
                    if (raw === '' && !hadSaved) return;
                    var qNum = raw === '' ? null : Number(raw);
                    if (qNum !== null && (!isFinite(qNum) || qNum < 0)) {
                        invalid = true;
                        return;
                    }
                    counts.push({
                        product_id: pid,
                        quantity: qNum === null ? '' : String(qNum),
                        delete: qNum === null,
                        unit: unitVal,
                        notes: notes
                    });
                });
            }
            if (invalid) {
                showToast('مقادیر شمارش فیزیکی انبار باید عدد غیرمنفی معتبر باشند.', 'danger');
                return;
            }
            btnSaveWarehouseCounts.disabled = true;
            apiFetch(urls.warehouseCounts, {
                method: 'POST',
                body: JSON.stringify({
                    phase: whPhase,
                    warehouse_id: Number(whCountSelect.value),
                    use_physical_count: usePhys,
                    counts: counts
                })
            }).then(function () {
                showToast('تنظیمات و شمارش انبار با موفقیت ذخیره شد.', 'ok');
                return Promise.all([loadWarehouseCounts(), refreshDashboardReport()]);
            }).catch(function (err) {
                showToast(err.message, 'danger');
            }).finally(function () {
                btnSaveWarehouseCounts.disabled = isFinalized;
            });
        });
    }

    var btnApplyWarehouseAdjust = document.getElementById('btnApplyWarehouseAdjust');
    if (btnApplyWarehouseAdjust) {
        btnApplyWarehouseAdjust.addEventListener('click', function () {
            if (isFinalized || !urls.warehouseAdjust || !whCountSelect || !whCountSelect.value) return;
            if (whSavedState.adjustment_voucher_id || whSavedState.adjustment_voucher_number) {
                showToast('برای این انبار در این دوره قبلاً حواله تعدیل فعال صادر شده است.', 'warn');
                updateWarehouseHeaderUI();
                return;
            }
            if (!window.confirm('بر اساس اختلاف شمارش فیزیکی آخر دوره و موجودی سیستمی، حواله تعدیل انبار ثبت و نهایی شود؟')) {
                return;
            }
            btnApplyWarehouseAdjust.disabled = true;
            apiFetch(urls.warehouseAdjust, {
                method: 'POST',
                body: JSON.stringify({ warehouse_id: Number(whCountSelect.value) })
            }).then(function (data) {
                if (data.voucher_number) {
                    whSavedState.adjustment_voucher_id = data.voucher_id || null;
                    whSavedState.adjustment_voucher_number = data.voucher_number;
                    updateWarehouseHeaderUI();
                    showToast('حواله تعدیل ' + data.voucher_number + ' با موفقیت ثبت شد.', 'ok');
                } else {
                    showToast(data.message || 'اختلافی برای ثبت حواله تعدیل وجود نداشت.', 'info');
                }
                return Promise.all([loadWarehouseCounts(), refreshDashboardReport()]);
            }).catch(function (err) {
                showToast(err.message, 'danger');
            }).finally(function () {
                btnApplyWarehouseAdjust.disabled = isFinalized || Boolean(whSavedState.adjustment_voucher_id || whSavedState.adjustment_voucher_number);
            });
        });
    }

    /* ── Initial Render ── */
    bindReportRowClicks();
    if (activeTab === 'report') {
        renderCharts();
    } else if (activeTab === 'sections') {
        loadSectionCounts();
    } else if (activeTab === 'warehouses') {
        loadWarehouseCounts();
    }
})();
