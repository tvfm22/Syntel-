from __future__ import annotations

import csv
import io
import json
from datetime import date
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP

import jdatetime
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import Http404
from django.http import HttpResponse
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.shortcuts import redirect
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone

from ..models import Category
from ..models import CogsReport
from ..models import Department
from ..models import KukerItem
from ..models import MenuSection
from ..models import PeriodInventoryCount
from ..models import PeriodWarehouseAuditMode
from ..models import Product
from ..models import ReconciliationPeriod
from ..models import Warehouse
from ..services.inventory import InventoryServiceError
from ..services.reconciliation import apply_warehouse_closing_adjustment
from ..services.reconciliation import carry_over_closing_to_opening
from ..services.reconciliation import compute_reconciliation_report
from ..services.units import smallest_unit_of
from ..services.units import unit_conversion_factor
from ..services.units import units_are_compatible
from .consumption_reports import _build_product_pricing_map
from .helpers import _format_jalali_date
from .helpers import _normalize_numeric_str
from .helpers import _parse_decimal
from .helpers import _parse_jalali_date
from .helpers import custom_login_required
from .helpers import get_cafe_from_request
from .helpers import role_required


_RECONCILIATION_ROLES = ['admin', 'manager', 'ceo', 'warehouse']
_VALID_TABS = {'report', 'sections', 'warehouses'}
_VALID_PHASES = {PeriodInventoryCount.PHASE_OPENING, PeriodInventoryCount.PHASE_CLOSING}


def _wants_json(request) -> bool:
    if request.GET.get('format') == 'json':
        return True
    if 'application/json' in (request.content_type or '').lower():
        return True
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return True
    accept = request.headers.get('Accept') or ''
    return 'application/json' in accept and 'text/html' not in accept


def _json_error(message: str, status: int = 400) -> JsonResponse:
    return JsonResponse({'ok': False, 'error': message}, status=status)


def _format_validation_error(exc: ValidationError) -> str:
    if hasattr(exc, 'message_dict') and exc.message_dict:
        parts: list[str] = []
        for msgs in exc.message_dict.values():
            parts.extend(str(m) for m in msgs)
        if parts:
            return ' '.join(parts)
    if hasattr(exc, 'messages') and exc.messages:
        return ' '.join(str(m) for m in exc.messages)
    return str(exc)


def _parse_int(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = _normalize_numeric_str(value)
    if text.startswith('+'):
        text = text[1:]
    return int(text) if text.isdigit() else None


def _parse_bool(value, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ('1', 'true', 'yes', 'on'):
        return True
    if text in ('0', 'false', 'no', 'off', ''):
        return False
    return default


def _parse_reconciliation_date(raw) -> date | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    text = _normalize_numeric_str(raw)
    if not text:
        return None
    if '/' in text:
        return _parse_jalali_date(text)
    if '-' in text:
        parts = text.split('-')
        if len(parts) == 3 and all(p.isdigit() for p in parts):
            year = int(parts[0])
            if year < 1700:
                try:
                    return jdatetime.date(year, int(parts[1]), int(parts[2])).togregorian()
                except (ValueError, TypeError, OverflowError):
                    return None
    return _parse_jalali_date(text)


def _read_request_data(request):
    content_type = (request.content_type or '').lower()
    if 'application/json' in content_type:
        if not request.body:
            return {}, True, None
        try:
            payload = json.loads(request.body.decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            return None, True, 'داده JSON ارسالی معتبر نیست.'
        if not isinstance(payload, dict):
            return None, True, 'ساختار داده ارسالی باید آبجکت JSON باشد.'
        return payload, True, None

    if request.POST:
        return request.POST, False, None

    if request.body:
        try:
            payload = json.loads(request.body.decode('utf-8'))
            if isinstance(payload, dict):
                return payload, True, None
        except (ValueError, UnicodeDecodeError):
            pass

    return request.POST, False, None


def _json_safe(value):
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, set):
        return [_json_safe(v) for v in sorted(value, key=str)]
    return value


def _serialize_period(period: ReconciliationPeriod | None) -> dict | None:
    if period is None:
        return None
    return {
        'id': period.id,
        'title': period.title,
        'period_start': period.period_start.isoformat(),
        'period_end': period.period_end.isoformat(),
        'period_start_jalali': _format_jalali_date(period.period_start),
        'period_end_jalali': _format_jalali_date(period.period_end),
        'status': period.status,
        'status_label': period.get_status_display(),
        'cogs_report_id': period.cogs_report_id,
        'previous_period_id': period.previous_period_id,
        'notes': period.notes or '',
        'finalized_at': period.finalized_at.isoformat() if period.finalized_at else None,
    }


def _require_cafe_json(request):
    cafe = get_cafe_from_request(request)
    if cafe is None:
        return None, _json_error('کافهٔ فعال یافت نشد.', status=404)
    return cafe, None


def _get_period_for_cafe_json(cafe, period_id: int):
    period = (
        ReconciliationPeriod.objects
        .filter(id=period_id, cafe=cafe)
        .select_related('cogs_report', 'previous_period', 'created_by', 'finalized_by')
        .first()
    )
    if period is None:
        return None, _json_error('دوره کنترل مصرف یافت نشد.', status=404)
    return period, None


def _extract_report_filters(request) -> dict:
    section_id = _parse_int(request.GET.get('section_id'))
    category_id = _parse_int(request.GET.get('category_id'))
    search = (request.GET.get('search') or request.GET.get('q') or '').strip()
    only_recipe_items = _parse_bool(request.GET.get('only_recipe_items'), default=False)
    return {
        'section_id': section_id,
        'category_id': category_id,
        'search': search,
        'only_recipe_items': only_recipe_items,
    }


def _parse_json_list_field(raw_value, field_label: str):
    if raw_value is None or raw_value == '':
        return [], None
    if isinstance(raw_value, list):
        return raw_value, None
    if isinstance(raw_value, str):
        try:
            parsed = json.loads(raw_value)
        except (ValueError, TypeError):
            return None, f'قالب فیلد «{field_label}» نامعتبر است.'
        if not isinstance(parsed, list):
            return None, f'فیلد «{field_label}» باید فهرست باشد.'
        return parsed, None
    return None, f'فیلد «{field_label}» باید فهرست باشد.'


@custom_login_required
@role_required(_RECONCILIATION_ROLES)
def reconciliation_dashboard(request):
    cafe = get_cafe_from_request(request)
    wants_json = _wants_json(request)
    if cafe is None:
        if wants_json:
            return _json_error('کافهٔ فعال یافت نشد.', status=404)
        raise Http404('کافهٔ فعال یافت نشد')

    filters = _extract_report_filters(request)
    active_tab = (request.GET.get('tab') or 'report').strip()
    if active_tab not in _VALID_TABS:
        active_tab = 'report'

    periods = list(
        ReconciliationPeriod.objects
        .filter(cafe=cafe)
        .select_related('cogs_report', 'previous_period', 'created_by', 'finalized_by')
        .order_by('-period_end', '-id')
    )

    requested_period_id = _parse_int(request.GET.get('period') or request.GET.get('period_id'))
    active_period = None
    if requested_period_id is not None:
        active_period = next((p for p in periods if p.id == requested_period_id), None)
        if active_period is None:
            if wants_json:
                return _json_error('دوره کنترل مصرف یافت نشد.', status=404)
            raise Http404('دوره کنترل مصرف یافت نشد')
    elif periods:
        active_period = periods[0]

    report = (
        compute_reconciliation_report(
            active_period,
            section_id=filters['section_id'],
            category_id=filters['category_id'],
            search=filters['search'],
            only_recipe_items=filters['only_recipe_items'],
        )
        if active_period is not None
        else None
    )

    if request.GET.get('format') == 'json':
        return JsonResponse({
            'ok': True,
            'period': _serialize_period(active_period),
            'report': _json_safe(report),
        })

    departments = list(Department.objects.filter(cafe=cafe, is_active=True).order_by('name'))
    warehouses = list(Warehouse.objects.filter(cafe=cafe, is_active=True).order_by('name'))
    categories = list(
        Category.objects
        .filter(cafe=cafe, is_active=True)
        .select_related('parent')
        .order_by('parent__name', 'name')
    )
    menu_sections = list(
        MenuSection.objects
        .filter(cafe=cafe, is_active=True)
        .select_related('department')
        .order_by('kind', 'display_order', 'name')
    )
    products = list(
        Product.objects
        .filter(cafe=cafe, is_active=True)
        .select_related('unit', 'category')
        .prefetch_related('departments')
        .order_by('name')
    )
    pricing_map = _build_product_pricing_map(products, cafe=cafe)
    product_bootstrap_rows = []
    for p in products:
        canon_u = (
            smallest_unit_of(p.smallest_unit) if p.smallest_unit
            else (smallest_unit_of(p.unit.name) if (p.unit_id and p.unit and p.unit.name) else 'عدد')
        )
        p_info = pricing_map.get(p.id) or {}
        calc_unit_price = 0.0
        if p_info.get('has_price') and p_info.get('price_Basis_amount') is not None:
            b_unit = (p_info.get('basis_unit') or '').strip()
            b_price = Decimal(str(p_info['price_Basis_amount']))
            if not b_unit or not canon_u or units_are_compatible(b_unit, canon_u):
                _, pf = unit_conversion_factor(b_unit, canon_u)
                calc_unit_price = float((b_price * pf).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))
        elif p.base_unit_price is not None:
            calc_unit_price = float(p.base_unit_price)
        product_bootstrap_rows.append({
            'id': p.id,
            'name': p.name,
            'unit': (p.unit.name if p.unit_id and p.unit else (p.smallest_unit or '')),
            'smallest_unit': p.smallest_unit or '',
            'unit_price': calc_unit_price,
            'base_unit_price': float(p.base_unit_price) if p.base_unit_price is not None else calc_unit_price,
            'category_id': p.category_id,
            'category_name': p.category.name if p.category_id and p.category else '',
            'department_ids': [d.id for d in p.departments.all()],
        })
    prep_items = list(
        KukerItem.objects
        .filter(cafe=cafe, kind=KukerItem.KIND_PREP)
        .select_related('section', 'section__department')
        .order_by('name')
    )
    cogs_reports = list(
        CogsReport.objects
        .filter(cafe=cafe)
        .order_by('-period_end', '-id')[:50]
    )

    pid = active_period.id if active_period else None
    urls = {
        'dashboard': reverse('reconciliation_dashboard', kwargs={'cafe_code': cafe.code}),
        'periodCreate': reverse('reconciliation_period_create', kwargs={'cafe_code': cafe.code}),
        'periodUpdate': reverse('reconciliation_period_update', kwargs={'cafe_code': cafe.code, 'period_id': pid}) if pid else '',
        'periodFinalize': reverse('reconciliation_period_finalize', kwargs={'cafe_code': cafe.code, 'period_id': pid}) if pid else '',
        'periodDelete': reverse('reconciliation_period_delete', kwargs={'cafe_code': cafe.code, 'period_id': pid}) if pid else '',
        'sectionCounts': reverse('reconciliation_section_counts_api', kwargs={'cafe_code': cafe.code, 'period_id': pid}) if pid else '',
        'warehouseCounts': reverse('reconciliation_warehouse_counts_api', kwargs={'cafe_code': cafe.code, 'period_id': pid}) if pid else '',
        'warehouseAdjust': reverse('reconciliation_warehouse_apply_adjustment', kwargs={'cafe_code': cafe.code, 'period_id': pid}) if pid else '',
        'exportCsv': reverse('reconciliation_export_csv', kwargs={'cafe_code': cafe.code, 'period_id': pid}) if pid else '',
        'sectionSave': reverse('cogs_section_save', kwargs={'cafe_code': cafe.code}),
    }

    bootstrap_data = {
        'cafeCode': cafe.code,
        'activePeriodId': pid,
        'isFinalized': bool(active_period and active_period.status == ReconciliationPeriod.STATUS_FINALIZED),
        'activeTab': active_tab,
        'filters': filters,
        'report': _json_safe(report),
        'periods': [_serialize_period(p) for p in periods],
        'departments': [
            {
                'id': d.id,
                'name': d.name,
                'is_recipe_department': bool(d.is_recipe_department),
                'warehouse_id': d.warehouse_id,
            }
            for d in departments
        ],
        'warehouses': [
            {
                'id': w.id,
                'name': w.name,
                'code': w.code,
            }
            for w in warehouses
        ],
        'products': product_bootstrap_rows,
        'prepItems': [
            {
                'id': item.id,
                'name': item.name,
                'unit': item.out_unit or '',
                'out_qty': float(item.out_qty) if item.out_qty is not None else 1.0,
                'section_id': item.section_id,
                'section_name': item.section.name if item.section_id and item.section else '',
                'department_id': item.section.department_id if (item.section_id and item.section) else None,
            }
            for item in prep_items
        ],
        'menuSections': [
            {
                'id': ms.id,
                'name': ms.name,
                'kind': ms.kind,
                'department_id': ms.department_id,
                'department_name': ms.department.name if ms.department_id and ms.department else '',
            }
            for ms in menu_sections
        ],
        'cogsReports': [
            {
                'id': cr.id,
                'period_start': cr.period_start.isoformat(),
                'period_end': cr.period_end.isoformat(),
                'period_start_jalali': _format_jalali_date(cr.period_start),
                'period_end_jalali': _format_jalali_date(cr.period_end),
                'label': f'{_format_jalali_date(cr.period_start)} تا {_format_jalali_date(cr.period_end)}',
            }
            for cr in cogs_reports
        ],
        'urls': urls,
    }

    context = {
        'cafe': cafe,
        'cafe_code': cafe.code,
        'cogs_page': 'reconciliation',
        'active_tab': active_tab,
        'periods': periods,
        'active_period': active_period,
        'active_period_start_jalali': _format_jalali_date(active_period.period_start) if active_period else '',
        'active_period_end_jalali': _format_jalali_date(active_period.period_end) if active_period else '',
        'cogs_reports': cogs_reports,
        'departments': departments,
        'warehouses': warehouses,
        'categories': categories,
        'menu_sections': menu_sections,
        'products': products,
        'prep_items': prep_items,
        'filters': filters,
        'report': report,
        'bootstrap_data': bootstrap_data,
    }
    return render(request, 'reconciliation/variance_report.html', context)


@custom_login_required
@role_required(_RECONCILIATION_ROLES)
def reconciliation_period_create(request):
    if request.method != 'POST':
        return _json_error('متد پشتیبانی نمی‌شود.', status=405)

    cafe, err_resp = _require_cafe_json(request)
    if err_resp:
        return err_resp

    data, is_json_body, parse_err = _read_request_data(request)
    wants_json = _wants_json(request) or is_json_body
    if parse_err:
        return _json_error(parse_err, status=400)

    period_start = _parse_reconciliation_date(data.get('period_start'))
    period_end = _parse_reconciliation_date(data.get('period_end'))
    if not period_start or not period_end:
        msg = 'تاریخ شروع و پایان دوره الزامی و باید معتبر باشد.'
        if wants_json:
            return _json_error(msg, status=400)
        messages.error(request, msg)
        return redirect('reconciliation_dashboard', cafe_code=cafe.code)

    title = (data.get('title') or '').strip()[:150]
    if not title:
        title = f'دوره {_format_jalali_date(period_start)} تا {_format_jalali_date(period_end)}'[:150]

    cogs_report = None
    raw_cogs_id = data.get('cogs_report_id')
    if raw_cogs_id not in (None, '') and str(raw_cogs_id).strip() != '':
        cogs_id = _parse_int(raw_cogs_id)
        if not cogs_id:
            msg = 'شناسه گزارش فروش منو معتبر نیست.'
            if wants_json:
                return _json_error(msg, status=400)
            messages.error(request, msg)
            return redirect('reconciliation_dashboard', cafe_code=cafe.code)
        cogs_report = CogsReport.objects.filter(id=cogs_id, cafe=cafe).first()
        if cogs_report is None:
            msg = 'گزارش فروش منو یافت نشد یا متعلق به کافه دیگری است.'
            if wants_json:
                return _json_error(msg, status=400)
            messages.error(request, msg)
            return redirect('reconciliation_dashboard', cafe_code=cafe.code)

    previous_period = None
    raw_prev_id = data.get('previous_period_id')
    if raw_prev_id not in (None, '') and str(raw_prev_id).strip() != '':
        prev_id = _parse_int(raw_prev_id)
        if not prev_id:
            msg = 'شناسه دوره قبلی معتبر نیست.'
            if wants_json:
                return _json_error(msg, status=400)
            messages.error(request, msg)
            return redirect('reconciliation_dashboard', cafe_code=cafe.code)
        previous_period = ReconciliationPeriod.objects.filter(id=prev_id, cafe=cafe).first()
        if previous_period is None:
            msg = 'دوره قبلی یافت نشد یا متعلق به کافه دیگری است.'
            if wants_json:
                return _json_error(msg, status=400)
            messages.error(request, msg)
            return redirect('reconciliation_dashboard', cafe_code=cafe.code)

    carry_over = _parse_bool(data.get('carry_over'), default=False)
    notes = (data.get('notes') or '').strip()

    try:
        with transaction.atomic():
            period = ReconciliationPeriod(
                cafe=cafe,
                title=title,
                period_start=period_start,
                period_end=period_end,
                cogs_report=cogs_report,
                previous_period=previous_period,
                notes=notes,
                created_by=request.user,
            )
            period.full_clean()
            period.save()

            carried_count = 0
            if carry_over and previous_period is not None:
                carried_count = carry_over_closing_to_opening(
                    previous_period, period, user=request.user,
                )
    except ValidationError as exc:
        msg = _format_validation_error(exc)
        if wants_json:
            return _json_error(msg, status=400)
        messages.error(request, msg)
        return redirect('reconciliation_dashboard', cafe_code=cafe.code)

    if wants_json:
        return JsonResponse({
            'ok': True,
            'period': _serialize_period(period),
            'carried_count': carried_count,
        })

    messages.success(request, f'دوره «{period.title}» با موفقیت ایجاد شد.')
    dash_url = reverse('reconciliation_dashboard', kwargs={'cafe_code': cafe.code})
    return redirect(f'{dash_url}?period={period.id}')


@custom_login_required
@role_required(_RECONCILIATION_ROLES)
def reconciliation_period_update(request, period_id: int):
    if request.method != 'POST':
        return _json_error('متد پشتیبانی نمی‌شود.', status=405)

    cafe, err_resp = _require_cafe_json(request)
    if err_resp:
        return err_resp

    period, err_resp = _get_period_for_cafe_json(cafe, period_id)
    if err_resp:
        return err_resp

    if period.status == ReconciliationPeriod.STATUS_FINALIZED:
        return _json_error('دوره نهایی‌شده قابل ویرایش نیست.', status=400)

    data, _, parse_err = _read_request_data(request)
    if parse_err:
        return _json_error(parse_err, status=400)

    try:
        with transaction.atomic():
            if 'title' in data:
                title = (data.get('title') or '').strip()[:150]
                if not title:
                    raise ValidationError({'title': 'عنوان دوره نمی‌تواند خالی باشد.'})
                period.title = title

            if 'period_start' in data and data.get('period_start') not in (None, ''):
                parsed_start = _parse_reconciliation_date(data.get('period_start'))
                if parsed_start is None:
                    raise ValidationError({'period_start': 'تاریخ شروع دوره معتبر نیست.'})
                period.period_start = parsed_start

            if 'period_end' in data and data.get('period_end') not in (None, ''):
                parsed_end = _parse_reconciliation_date(data.get('period_end'))
                if parsed_end is None:
                    raise ValidationError({'period_end': 'تاریخ پایان دوره معتبر نیست.'})
                period.period_end = parsed_end

            if 'notes' in data:
                period.notes = (data.get('notes') or '').strip()

            if 'cogs_report_id' in data:
                raw_cogs_id = data.get('cogs_report_id')
                if raw_cogs_id in (None, '') or str(raw_cogs_id).strip() == '':
                    period.cogs_report = None
                else:
                    cogs_id = _parse_int(raw_cogs_id)
                    if not cogs_id:
                        raise ValidationError({'cogs_report': 'شناسه گزارش فروش منو معتبر نیست.'})
                    cogs_report = CogsReport.objects.filter(id=cogs_id, cafe=cafe).first()
                    if cogs_report is None:
                        raise ValidationError({'cogs_report': 'گزارش فروش منو یافت نشد یا متعلق به کافه دیگری است.'})
                    period.cogs_report = cogs_report

            if 'previous_period_id' in data:
                raw_prev_id = data.get('previous_period_id')
                if raw_prev_id in (None, '') or str(raw_prev_id).strip() == '':
                    period.previous_period = None
                else:
                    prev_id = _parse_int(raw_prev_id)
                    if not prev_id:
                        raise ValidationError({'previous_period': 'شناسه دوره قبلی معتبر نیست.'})
                    prev_period = ReconciliationPeriod.objects.filter(id=prev_id, cafe=cafe).first()
                    if prev_period is None:
                        raise ValidationError({'previous_period': 'دوره قبلی یافت نشد یا متعلق به کافه دیگری است.'})
                    period.previous_period = prev_period

            period.full_clean()
            period.save()

            if 'section_mappings' in data and data.get('section_mappings') not in (None, ''):
                mappings, map_err = _parse_json_list_field(data.get('section_mappings'), 'section_mappings')
                if map_err:
                    raise ValidationError(map_err)
                for mapping in mappings:
                    if not isinstance(mapping, dict):
                        raise ValidationError('هر نگاشت بخش منو باید آبجکت باشد.')
                    sec_id = _parse_int(mapping.get('section_id'))
                    if not sec_id:
                        raise ValidationError('شناسه بخش منو معتبر نیست.')
                    sec = MenuSection.objects.filter(id=sec_id, cafe=cafe).first()
                    if sec is None:
                        raise ValidationError('بخش منو یافت نشد یا متعلق به کافه دیگری است.')

                    raw_dept_id = mapping.get('department_id')
                    if raw_dept_id in (None, '') or str(raw_dept_id).strip() == '':
                        dept = None
                    else:
                        dept_id = _parse_int(raw_dept_id)
                        if not dept_id:
                            raise ValidationError('شناسه سکشن معتبر نیست.')
                        dept = Department.objects.filter(id=dept_id, cafe=cafe).first()
                        if dept is None:
                            raise ValidationError('سکشن انتخاب‌شده یافت نشد یا متعلق به کافه دیگری است.')

                    sec.department = dept
                    sec.full_clean()
                    sec.save(update_fields=['department'])

            carried_count = 0
            if _parse_bool(data.get('carry_over'), default=False):
                source_period = period.previous_period
                raw_source_id = data.get('source_period_id')
                if raw_source_id not in (None, '') and str(raw_source_id).strip() != '':
                    source_id = _parse_int(raw_source_id)
                    if not source_id:
                        raise ValidationError('شناسه دوره مبدأ برای انتقال معتبر نیست.')
                    source_period = ReconciliationPeriod.objects.filter(id=source_id, cafe=cafe).first()
                    if source_period is None:
                        raise ValidationError('دوره مبدأ برای انتقال یافت نشد یا متعلق به کافه دیگری است.')
                if source_period is None:
                    raise ValidationError('برای انتقال موجودی، ابتدا دوره قبلی را انتخاب کنید.')
                carried_count = carry_over_closing_to_opening(
                    source_period, period, user=request.user,
                )
    except ValidationError as exc:
        return _json_error(_format_validation_error(exc), status=400)

    return JsonResponse({
        'ok': True,
        'period': _serialize_period(period),
        'carried_count': carried_count,
    })


@custom_login_required
@role_required(_RECONCILIATION_ROLES)
def reconciliation_period_finalize(request, period_id: int):
    if request.method != 'POST':
        return _json_error('متد پشتیبانی نمی‌شود.', status=405)

    cafe, err_resp = _require_cafe_json(request)
    if err_resp:
        return err_resp

    period, err_resp = _get_period_for_cafe_json(cafe, period_id)
    if err_resp:
        return err_resp

    if period.status == ReconciliationPeriod.STATUS_FINALIZED:
        return _json_error('این دوره قبلاً نهایی شده است.', status=400)

    period.status = ReconciliationPeriod.STATUS_FINALIZED
    period.finalized_by = request.user
    period.finalized_at = timezone.now()
    period.save(update_fields=['status', 'finalized_by', 'finalized_at', 'updated_at'])

    return JsonResponse({
        'ok': True,
        'period': _serialize_period(period),
    })


@custom_login_required
@role_required(_RECONCILIATION_ROLES)
def reconciliation_period_delete(request, period_id: int):
    if request.method != 'POST':
        return _json_error('متد پشتیبانی نمی‌شود.', status=405)

    cafe, err_resp = _require_cafe_json(request)
    if err_resp:
        return err_resp

    period, err_resp = _get_period_for_cafe_json(cafe, period_id)
    if err_resp:
        return err_resp

    if period.status == ReconciliationPeriod.STATUS_FINALIZED:
        return _json_error('دوره نهایی‌شده قابل حذف نیست.', status=400)

    period.delete()
    return JsonResponse({'ok': True})


@custom_login_required
@role_required(_RECONCILIATION_ROLES)
def reconciliation_section_counts_api(request, period_id: int):
    cafe, err_resp = _require_cafe_json(request)
    if err_resp:
        return err_resp

    period, err_resp = _get_period_for_cafe_json(cafe, period_id)
    if err_resp:
        return err_resp

    if request.method == 'GET':
        qs = (
            PeriodInventoryCount.objects
            .filter(period=period, scope=PeriodInventoryCount.SCOPE_SECTION)
            .select_related('department', 'product__unit', 'prep_item', 'counted_by')
            .order_by('phase', 'department__name', 'id')
        )
        phase_filter = (request.GET.get('phase') or '').strip()
        if phase_filter in _VALID_PHASES:
            qs = qs.filter(phase=phase_filter)
        dept_filter = _parse_int(request.GET.get('department_id'))
        if dept_filter is not None:
            qs = qs.filter(department_id=dept_filter)

        counts = [
            {
                'id': c.id,
                'phase': c.phase,
                'department_id': c.department_id,
                'department_name': c.department.name if c.department is not None else '',
                'kind': 'prep' if c.prep_item_id else 'raw',
                'product_id': c.product_id,
                'prep_item_id': c.prep_item_id,
                'item_name': c.prep_item.name if c.prep_item is not None else (c.product.name if c.product is not None else ''),
                'quantity': float(c.quantity),
                'unit': c.unit,
                'source': c.source,
                'notes': c.notes,
                'counted_at': c.counted_at.isoformat() if c.counted_at else None,
            }
            for c in qs
        ]
        return JsonResponse({
            'ok': True,
            'period_id': period.id,
            'is_finalized': period.status == ReconciliationPeriod.STATUS_FINALIZED,
            'counts': counts,
        })

    if request.method != 'POST':
        return _json_error('متد پشتیبانی نمی‌شود.', status=405)

    if period.status == ReconciliationPeriod.STATUS_FINALIZED:
        return _json_error('دوره نهایی‌شده قابل تغییر نیست.', status=400)

    data, _, parse_err = _read_request_data(request)
    if parse_err:
        return _json_error(parse_err, status=400)

    if 'counts' in data:
        entries, list_err = _parse_json_list_field(data.get('counts'), 'counts')
        if list_err:
            return _json_error(list_err, status=400)
    elif any(k in data for k in ('product_id', 'prep_item_id', 'item_id')):
        entries = [data]
    else:
        entries = []

    default_phase = (data.get('phase') or '').strip()
    default_dept_id = _parse_int(data.get('department_id'))

    saved_count = 0
    deleted_count = 0
    try:
        with transaction.atomic():
            for idx, entry in enumerate(entries, start=1):
                if not isinstance(entry, dict):
                    raise ValidationError(f'ردیف {idx}: ساختار شمارش نامعتبر است.')

                phase = (entry.get('phase') or default_phase or '').strip()
                if phase not in _VALID_PHASES:
                    raise ValidationError(f'ردیف {idx}: مرحله شمارش باید opening یا closing باشد.')

                dept_id = _parse_int(
                    entry.get('department_id')
                    if entry.get('department_id') not in (None, '')
                    else default_dept_id
                )
                if not dept_id:
                    raise ValidationError(f'ردیف {idx}: انتخاب سکشن الزامی است.')
                dept = Department.objects.filter(id=dept_id, cafe=cafe).first()
                if dept is None:
                    raise ValidationError(f'ردیف {idx}: سکشن یافت نشد یا متعلق به کافه دیگری است.')

                kind = (entry.get('kind') or '').strip().lower()
                product_id = _parse_int(entry.get('product_id'))
                prep_item_id = _parse_int(entry.get('prep_item_id'))
                if kind == 'prep' and prep_item_id is None:
                    prep_item_id = _parse_int(entry.get('item_id'))
                elif kind != 'prep' and product_id is None and prep_item_id is None:
                    product_id = _parse_int(entry.get('item_id'))

                if (product_id is not None) == (prep_item_id is not None):
                    raise ValidationError(
                        f'ردیف {idx}: دقیقاً یکی از کالای خام یا آیتم نیمه‌آماده باید مشخص شود.'
                    )

                product = None
                prep_item = None
                if prep_item_id is not None:
                    prep_item = KukerItem.objects.filter(
                        id=prep_item_id, cafe=cafe, kind=KukerItem.KIND_PREP,
                    ).first()
                    if prep_item is None:
                        raise ValidationError(
                            f'ردیف {idx}: آیتم نیمه‌آماده یافت نشد یا متعلق به کافه دیگری است.'
                        )
                else:
                    product = (
                        Product.objects.select_related('unit')
                        .filter(id=product_id, cafe=cafe)
                        .first()
                    )
                    if product is None:
                        raise ValidationError(
                            f'ردیف {idx}: کالا یافت نشد یا متعلق به کافه دیگری است.'
                        )

                lookup = {
                    'period': period,
                    'phase': phase,
                    'scope': PeriodInventoryCount.SCOPE_SECTION,
                    'department': dept,
                }
                if prep_item is not None:
                    lookup['prep_item'] = prep_item
                else:
                    lookup['product'] = product

                raw_qty = entry.get('quantity')
                should_delete = _parse_bool(entry.get('delete'), default=False) or (
                    raw_qty is None or str(raw_qty).strip() == ''
                )
                if should_delete:
                    deleted, _ = PeriodInventoryCount.objects.filter(**lookup).delete()
                    deleted_count += deleted
                    continue

                qty = _parse_decimal(raw_qty)
                if qty is None or qty < Decimal('0'):
                    raise ValidationError(f'ردیف {idx}: مقدار شمارش نامعتبر یا منفی است.')

                unit = (entry.get('unit') or '').strip()[:30]
                if not unit:
                    if prep_item is not None:
                        unit = (prep_item.out_unit or '').strip()[:30]
                    elif product is not None:
                        unit = (
                            (product.unit.name if product.unit_id and product.unit else product.smallest_unit)
                            or ''
                        ).strip()[:30]

                notes = (entry.get('notes') or '').strip()

                count_obj = PeriodInventoryCount.objects.filter(**lookup).first()
                if count_obj is None:
                    count_obj = PeriodInventoryCount(**lookup)
                count_obj.quantity = qty
                count_obj.unit = unit
                count_obj.source = PeriodInventoryCount.SOURCE_MANUAL
                count_obj.counted_by = request.user
                count_obj.notes = notes
                count_obj.full_clean()
                count_obj.save()
                saved_count += 1
    except ValidationError as exc:
        return _json_error(_format_validation_error(exc), status=400)

    return JsonResponse({
        'ok': True,
        'saved_count': saved_count,
        'deleted_count': deleted_count,
    })


@custom_login_required
@role_required(_RECONCILIATION_ROLES)
def reconciliation_warehouse_counts_api(request, period_id: int):
    cafe, err_resp = _require_cafe_json(request)
    if err_resp:
        return err_resp

    period, err_resp = _get_period_for_cafe_json(cafe, period_id)
    if err_resp:
        return err_resp

    if request.method == 'GET':
        modes_qs = (
            PeriodWarehouseAuditMode.objects
            .filter(period=period)
            .select_related('warehouse', 'adjustment_voucher')
            .order_by('phase', 'warehouse__name')
        )
        counts_qs = (
            PeriodInventoryCount.objects
            .filter(period=period, scope=PeriodInventoryCount.SCOPE_WAREHOUSE)
            .select_related('warehouse', 'product__unit', 'counted_by')
            .order_by('phase', 'warehouse__name', 'id')
        )

        phase_filter = (request.GET.get('phase') or '').strip()
        if phase_filter in _VALID_PHASES:
            modes_qs = modes_qs.filter(phase=phase_filter)
            counts_qs = counts_qs.filter(phase=phase_filter)

        wh_filter = _parse_int(request.GET.get('warehouse_id'))
        if wh_filter is not None:
            modes_qs = modes_qs.filter(warehouse_id=wh_filter)
            counts_qs = counts_qs.filter(warehouse_id=wh_filter)

        def _is_active_adj(mode_obj):
            if not mode_obj.adjustment_voucher_id:
                return False
            adj_v = mode_obj.adjustment_voucher
            return bool(adj_v and adj_v.status not in ('cancelled', 'reversed') and adj_v.reversed_at is None)

        return JsonResponse({
            'ok': True,
            'period_id': period.id,
            'is_finalized': period.status == ReconciliationPeriod.STATUS_FINALIZED,
            'modes': [
                {
                    'id': m.id,
                    'phase': m.phase,
                    'warehouse_id': m.warehouse_id,
                    'warehouse_name': m.warehouse.name if m.warehouse_id else '',
                    'use_physical_count': bool(m.use_physical_count),
                    'adjustment_voucher_id': m.adjustment_voucher_id if _is_active_adj(m) else None,
                    'adjustment_voucher_number': (
                        m.adjustment_voucher.voucher_number
                        if (_is_active_adj(m) and m.adjustment_voucher is not None)
                        else None
                    ),
                }
                for m in modes_qs
            ],
            'counts': [
                {
                    'id': c.id,
                    'phase': c.phase,
                    'warehouse_id': c.warehouse_id,
                    'warehouse_name': c.warehouse.name if c.warehouse is not None else '',
                    'product_id': c.product_id,
                    'product_name': c.product.name if c.product is not None else '',
                    'quantity': float(c.quantity),
                    'unit': c.unit,
                    'source': c.source,
                    'notes': c.notes,
                    'counted_at': c.counted_at.isoformat() if c.counted_at else None,
                }
                for c in counts_qs
            ],
        })

    if request.method != 'POST':
        return _json_error('متد پشتیبانی نمی‌شود.', status=405)

    if period.status == ReconciliationPeriod.STATUS_FINALIZED:
        return _json_error('دوره نهایی‌شده قابل تغییر نیست.', status=400)

    data, _, parse_err = _read_request_data(request)
    if parse_err:
        return _json_error(parse_err, status=400)

    if 'modes' in data:
        mode_entries, mode_err = _parse_json_list_field(data.get('modes'), 'modes')
        if mode_err:
            return _json_error(mode_err, status=400)
    elif 'use_physical_count' in data and 'warehouse_id' in data:
        mode_entries = [data]
    else:
        mode_entries = []

    if 'counts' in data:
        count_entries, cnt_err = _parse_json_list_field(data.get('counts'), 'counts')
        if cnt_err:
            return _json_error(cnt_err, status=400)
    elif 'product_id' in data:
        count_entries = [data]
    else:
        count_entries = []

    default_phase = (data.get('phase') or '').strip()
    default_wh_id = _parse_int(data.get('warehouse_id'))

    modes_saved = 0
    counts_saved = 0
    deleted_count = 0
    try:
        with transaction.atomic():
            for idx, m_entry in enumerate(mode_entries, start=1):
                if not isinstance(m_entry, dict):
                    raise ValidationError(f'حالت انبار ردیف {idx}: ساختار نامعتبر است.')
                phase = (m_entry.get('phase') or default_phase or '').strip()
                if phase not in _VALID_PHASES:
                    raise ValidationError(f'حالت انبار ردیف {idx}: مرحله باید opening یا closing باشد.')
                wh_id = _parse_int(
                    m_entry.get('warehouse_id')
                    if m_entry.get('warehouse_id') not in (None, '')
                    else default_wh_id
                )
                if not wh_id:
                    raise ValidationError(f'حالت انبار ردیف {idx}: انتخاب انبار الزامی است.')
                wh = Warehouse.objects.filter(id=wh_id, cafe=cafe).first()
                if wh is None:
                    raise ValidationError(f'حالت انبار ردیف {idx}: انبار یافت نشد یا متعلق به کافه دیگری است.')

                use_physical = _parse_bool(m_entry.get('use_physical_count'), default=False)
                mode_obj, _ = PeriodWarehouseAuditMode.objects.get_or_create(
                    period=period,
                    phase=phase,
                    warehouse=wh,
                    defaults={'use_physical_count': use_physical},
                )
                mode_obj.use_physical_count = use_physical
                mode_obj.full_clean()
                mode_obj.save()
                modes_saved += 1

            for idx, c_entry in enumerate(count_entries, start=1):
                if not isinstance(c_entry, dict):
                    raise ValidationError(f'شمارش انبار ردیف {idx}: ساختار نامعتبر است.')
                phase = (c_entry.get('phase') or default_phase or '').strip()
                if phase not in _VALID_PHASES:
                    raise ValidationError(f'شمارش انبار ردیف {idx}: مرحله باید opening یا closing باشد.')
                wh_id = _parse_int(
                    c_entry.get('warehouse_id')
                    if c_entry.get('warehouse_id') not in (None, '')
                    else default_wh_id
                )
                if not wh_id:
                    raise ValidationError(f'شمارش انبار ردیف {idx}: انتخاب انبار الزامی است.')
                wh = Warehouse.objects.filter(id=wh_id, cafe=cafe).first()
                if wh is None:
                    raise ValidationError(f'شمارش انبار ردیف {idx}: انبار یافت نشد یا متعلق به کافه دیگری است.')

                if _parse_int(c_entry.get('prep_item_id')) is not None:
                    raise ValidationError(f'شمارش انبار ردیف {idx}: ثبت آیتم نیمه‌آماده برای انبار مجاز نیست.')

                product_id = _parse_int(c_entry.get('product_id'))
                if not product_id:
                    raise ValidationError(f'شمارش انبار ردیف {idx}: انتخاب کالا الزامی است.')
                product = (
                    Product.objects.select_related('unit')
                    .filter(id=product_id, cafe=cafe)
                    .first()
                )
                if product is None:
                    raise ValidationError(f'شمارش انبار ردیف {idx}: کالا یافت نشد یا متعلق به کافه دیگری است.')

                lookup = {
                    'period': period,
                    'phase': phase,
                    'scope': PeriodInventoryCount.SCOPE_WAREHOUSE,
                    'warehouse': wh,
                    'product': product,
                }
                raw_qty = c_entry.get('quantity')
                should_delete = _parse_bool(c_entry.get('delete'), default=False) or (
                    raw_qty is None or str(raw_qty).strip() == ''
                )
                if should_delete:
                    deleted, _ = PeriodInventoryCount.objects.filter(**lookup).delete()
                    deleted_count += deleted
                    continue

                qty = _parse_decimal(raw_qty)
                if qty is None or qty < Decimal('0'):
                    raise ValidationError(f'شمارش انبار ردیف {idx}: مقدار شمارش نامعتبر یا منفی است.')

                unit = (c_entry.get('unit') or '').strip()[:30]
                if not unit:
                    unit = (
                        (product.unit.name if product.unit_id and product.unit else product.smallest_unit)
                        or ''
                    ).strip()[:30]

                notes = (c_entry.get('notes') or '').strip()

                count_obj = PeriodInventoryCount.objects.filter(**lookup).first()
                if count_obj is None:
                    count_obj = PeriodInventoryCount(**lookup)
                count_obj.quantity = qty
                count_obj.unit = unit
                count_obj.source = PeriodInventoryCount.SOURCE_MANUAL
                count_obj.counted_by = request.user
                count_obj.notes = notes
                count_obj.full_clean()
                count_obj.save()
                counts_saved += 1
    except ValidationError as exc:
        return _json_error(_format_validation_error(exc), status=400)

    return JsonResponse({
        'ok': True,
        'modes_saved': modes_saved,
        'counts_saved': counts_saved,
        'deleted_count': deleted_count,
    })


@custom_login_required
@role_required(_RECONCILIATION_ROLES)
def reconciliation_warehouse_apply_adjustment(request, period_id: int):
    if request.method != 'POST':
        return _json_error('متد پشتیبانی نمی‌شود.', status=405)

    cafe, err_resp = _require_cafe_json(request)
    if err_resp:
        return err_resp

    period, err_resp = _get_period_for_cafe_json(cafe, period_id)
    if err_resp:
        return err_resp

    if period.status == ReconciliationPeriod.STATUS_FINALIZED:
        return _json_error('دوره نهایی‌شده قابل تغییر نیست.', status=400)

    data, _, parse_err = _read_request_data(request)
    if parse_err:
        return _json_error(parse_err, status=400)

    wh_id = _parse_int(data.get('warehouse_id'))
    if not wh_id:
        return _json_error('انتخاب انبار الزامی است.', status=400)

    warehouse = Warehouse.objects.filter(id=wh_id, cafe=cafe).first()
    if warehouse is None:
        return _json_error('انبار یافت نشد یا متعلق به کافه دیگری است.', status=404)

    try:
        voucher = apply_warehouse_closing_adjustment(period, warehouse, request.user)
    except ValidationError as exc:
        return _json_error(_format_validation_error(exc), status=400)
    except InventoryServiceError as exc:
        return _json_error(str(exc), status=400)

    if voucher is None:
        return JsonResponse({
            'ok': True,
            'voucher_id': None,
            'voucher_number': None,
            'message': 'موجودی فیزیکی با موجودی سیستمی برابر است و نیازی به ثبت حواله تعدیل نیست.',
        })

    return JsonResponse({
        'ok': True,
        'voucher_id': voucher.id,
        'voucher_number': voucher.voucher_number,
    })


@custom_login_required
@role_required(_RECONCILIATION_ROLES)
def reconciliation_export_csv(request, period_id: int):
    cafe = get_cafe_from_request(request)
    if cafe is None:
        raise Http404('کافهٔ فعال یافت نشد')

    period = get_object_or_404(ReconciliationPeriod, id=period_id, cafe=cafe)
    filters = _extract_report_filters(request)
    report = compute_reconciliation_report(
        period,
        section_id=filters['section_id'],
        category_id=filters['category_id'],
        search=filters['search'],
        only_recipe_items=filters['only_recipe_items'],
    )

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        'کد کالا',
        'نام کالا',
        'دسته‌بندی',
        'واحد',
        'نوع کالا',
        'اول دوره انبار',
        'اول دوره سکشن‌ها',
        'کل اول دوره',
        'ورود به کافه',
        'مرجوعی به تامین‌کننده',
        'آخر دوره انبار',
        'آخر دوره سکشن‌ها',
        'کل آخر دوره',
        'مصرف واقعی (مقدار)',
        'مصرف واقعی (مبلغ)',
        'فروش منو (مقدار)',
        'فروش منو (مبلغ)',
        'ضایعات ثبت‌شده (مقدار)',
        'ضایعات ثبت‌شده (مبلغ)',
        'فروش مستقیم (مقدار)',
        'فروش مستقیم (مبلغ)',
        'سایر مصارف / پرسنلی (مقدار)',
        'سایر مصارف / پرسنلی (مبلغ)',
        'هدررفت نامشخص (مقدار)',
        'هدررفت نامشخص (مبلغ)',
        'مغایرت انبار (مقدار)',
        'مغایرت انبار (مبلغ)',
        'هشدار واحد',
    ])

    for item in report.get('cafe_items') or []:
        warnings_txt = ' | '.join(item.get('mismatch_warnings') or [])
        writer.writerow([
            item.get('product_id', ''),
            item.get('product_name', ''),
            item.get('category_name', ''),
            item.get('unit', ''),
            'غیررسپی' if item.get('is_non_recipe') else 'ماده رسپی',
            item.get('warehouse_opening_qty', 0),
            item.get('section_opening_qty', 0),
            item.get('opening_qty', 0),
            item.get('cafe_inflows_qty', 0),
            item.get('supplier_returns_qty', 0),
            item.get('warehouse_closing_qty', 0),
            item.get('section_closing_qty', 0),
            item.get('closing_qty', 0),
            item.get('actual_usage_qty', 0),
            item.get('actual_usage_cost', 0),
            item.get('menu_sales_qty', 0),
            item.get('menu_sales_cost', 0),
            item.get('recorded_waste_qty', 0),
            item.get('recorded_waste_cost', 0),
            item.get('direct_sales_qty', 0),
            item.get('direct_sales_cost', 0),
            item.get('other_usage_qty', 0),
            item.get('other_usage_cost', 0),
            item.get('unexplained_variance_qty', 0),
            item.get('unexplained_variance_cost', 0),
            item.get('warehouse_variance_qty', 0),
            item.get('warehouse_variance_cost', 0),
            warnings_txt,
        ])

    csv_content = ('\ufeff' + buf.getvalue()).encode('utf-8')
    response = HttpResponse(csv_content, content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = (
        f'attachment; filename="reconciliation_period_{period.id}.csv"'
    )
    return response
