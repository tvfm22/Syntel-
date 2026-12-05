"""Consumption control & inventory reconciliation calculation engine.

موتور محاسبات کنترل مصرف، بازسازی موجودی تاریخی انبارها، باز کردن نیمه‌آماده‌ها
(`prep`) و تفکیک ضایعات ثبت‌شده و مصارف غیرمنویی/پرسنلی از هدررفت نامشخص.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Set as AbstractSet
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import TypedDict

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from purchases.models import (
    Category,
    CogsReportLine,
    Department,
    KukerItem,
    KukerRecipeLine,
    MenuSection,
    OfficerAssignment,
    PeriodInventoryCount,
    PeriodWarehouseAuditMode,
    Product,
    PurchaseItem,
    ReconciliationPeriod,
    StockItem,
    StockRequest,
    StockTransaction,
    Unit,
    Warehouse,
    WarehouseRequest,
    WarehouseVoucher,
    WarehouseVoucherItem,
)
from purchases.services.inventory import finalize_voucher, save_voucher_with_number
from purchases.services.menu_cogs import _convert_qty_between_units, compute_cogs
from purchases.services.units import (
    convert_quantity_to_smallest_unit,
    smallest_unit_of,
    unit_conversion_factor,
    units_are_compatible,
)
from purchases.views.consumption_reports import _build_product_pricing_map
from purchases.views.helpers import _format_jalali_date, _item_section_name

_ZERO = Decimal('0')
_QTY_Q = Decimal('0.0001')
_COST_Q = Decimal('0.01')


def _q_qty(val: Decimal) -> Decimal:
    return Decimal(val or 0).quantize(_QTY_Q, rounding=ROUND_HALF_UP)


def _q_cost(val: Decimal) -> Decimal:
    return Decimal(val or 0).quantize(_COST_Q, rounding=ROUND_HALF_UP)


def _ensure_aware_dt(dt_or_date, *, end_of_day: bool = False) -> datetime:
    if isinstance(dt_or_date, datetime):
        dt = dt_or_date
    elif isinstance(dt_or_date, date):
        t = datetime.max.time() if end_of_day else datetime.min.time()
        dt = datetime.combine(dt_or_date, t)
    else:
        raise ValidationError('تاریخ/زمان نامعتبر است.')
    if timezone.is_naive(dt):
        return timezone.make_aware(dt)
    return dt


def _start_of_day(d: date | datetime) -> datetime:
    if isinstance(d, datetime):
        d = timezone.localtime(d).date() if timezone.is_aware(d) else d.date()
    return timezone.make_aware(datetime.combine(d, datetime.min.time()))


def _end_of_day(d: date | datetime) -> datetime:
    if isinstance(d, datetime):
        d = timezone.localtime(d).date() if timezone.is_aware(d) else d.date()
    return timezone.make_aware(datetime.combine(d, datetime.max.time()))


def get_warehouse_stock_as_of(
    cafe,
    as_of_dt,
    warehouse_ids=None,
    strict_before: bool = False,
) -> dict[tuple[int, int], Decimal]:
    """Reconstruct warehouse stock per ``(warehouse_id, product_id)`` as of ``as_of_dt``.

    Quantities are returned in each ``StockItem``'s own unit (``StockItem.unit``)
    using bulk queries (zero N+1).
    """
    if cafe is None or as_of_dt is None:
        return {}

    target_dt = _ensure_aware_dt(as_of_dt)

    si_qs = StockItem.objects.filter(
        warehouse__cafe=cafe,
        warehouse__isnull=False,
        product__isnull=False,
    )
    if warehouse_ids is not None:
        wh_id_list = [int(w) for w in warehouse_ids if w is not None]
        if not wh_id_list:
            return {}
        si_qs = si_qs.filter(warehouse_id__in=wh_id_list)

    stock_items = list(
        si_qs.values_list('id', 'warehouse_id', 'product_id', 'quantity', 'created_at')
    )
    if not stock_items:
        return {}

    si_ids = [row[0] for row in stock_items]
    txs_by_si: dict[int, list[tuple[datetime, Decimal, Decimal]]] = defaultdict(list)
    for si_id, created_at, prev_qty, new_qty in (
        StockTransaction.objects.filter(stock_item_id__in=si_ids)
        .order_by('stock_item_id', 'created_at', 'id')
        .values_list('stock_item_id', 'created_at', 'previous_quantity', 'new_quantity')
    ):
        tx_dt = _ensure_aware_dt(created_at) if created_at is not None else target_dt
        txs_by_si[si_id].append(
            (tx_dt, Decimal(str(prev_qty or 0)), Decimal(str(new_qty or 0)))
        )

    result: dict[tuple[int, int], Decimal] = {}
    for si_id, wh_id, prod_id, current_qty, si_created_at in stock_items:
        txs = txs_by_si.get(si_id)
        if txs:
            if strict_before:
                latest_before = None
                earliest_on_or_after = None
                for tx_dt, prev_qty, new_qty in txs:
                    if tx_dt < target_dt:
                        latest_before = new_qty
                    elif earliest_on_or_after is None:
                        earliest_on_or_after = prev_qty
                if latest_before is not None:
                    qty = latest_before
                elif earliest_on_or_after is not None:
                    qty = earliest_on_or_after
                else:
                    qty = _ZERO
            else:
                latest_up_to = None
                earliest_after = None
                for tx_dt, prev_qty, new_qty in txs:
                    if tx_dt <= target_dt:
                        latest_up_to = new_qty
                    elif earliest_after is None:
                        earliest_after = prev_qty
                if latest_up_to is not None:
                    qty = latest_up_to
                elif earliest_after is not None:
                    qty = earliest_after
                else:
                    qty = _ZERO
        else:
            si_dt = _ensure_aware_dt(si_created_at) if si_created_at is not None else target_dt
            in_range = (si_dt < target_dt) if strict_before else (si_dt <= target_dt)
            qty = Decimal(str(current_qty or 0)) if in_range else _ZERO

        key = (wh_id, prod_id)
        result[key] = result.get(key, _ZERO) + qty

    return result


def carry_over_closing_to_opening(source_period, target_period, user=None) -> int:
    """Copy closing counts and closing warehouse audit modes from ``source_period`` to ``target_period`` opening."""
    if source_period is None or target_period is None:
        raise ValidationError('دوره مبدأ و مقصد هر دو الزامی هستند.')
    if source_period.cafe_id != target_period.cafe_id:
        raise ValidationError('دوره مبدأ و مقصد باید متعلق به یک کافه باشند.')
    if source_period.id == target_period.id:
        raise ValidationError('دوره مبدأ و مقصد نمی‌توانند یکسان باشند.')
    if target_period.status == ReconciliationPeriod.STATUS_FINALIZED:
        raise ValidationError('امکان انتقال موجودی به دورهٔ نهایی‌شده وجود ندارد.')

    with transaction.atomic():
        closing_counts = list(
            PeriodInventoryCount.objects.filter(
                period=source_period,
                phase=PeriodInventoryCount.PHASE_CLOSING,
            )
        )
        carried = 0
        for sc in closing_counts:
            if sc.scope == PeriodInventoryCount.SCOPE_SECTION:
                if sc.product_id:
                    PeriodInventoryCount.objects.update_or_create(
                        period=target_period,
                        phase=PeriodInventoryCount.PHASE_OPENING,
                        scope=PeriodInventoryCount.SCOPE_SECTION,
                        department_id=sc.department_id,
                        product_id=sc.product_id,
                        defaults={
                            'warehouse_id': None,
                            'prep_item_id': None,
                            'quantity': sc.quantity,
                            'unit': sc.unit,
                            'source': PeriodInventoryCount.SOURCE_CARRIED,
                            'counted_by': user,
                            'notes': sc.notes,
                        },
                    )
                else:
                    PeriodInventoryCount.objects.update_or_create(
                        period=target_period,
                        phase=PeriodInventoryCount.PHASE_OPENING,
                        scope=PeriodInventoryCount.SCOPE_SECTION,
                        department_id=sc.department_id,
                        prep_item_id=sc.prep_item_id,
                        defaults={
                            'warehouse_id': None,
                            'product_id': None,
                            'quantity': sc.quantity,
                            'unit': sc.unit,
                            'source': PeriodInventoryCount.SOURCE_CARRIED,
                            'counted_by': user,
                            'notes': sc.notes,
                        },
                    )
            else:
                PeriodInventoryCount.objects.update_or_create(
                    period=target_period,
                    phase=PeriodInventoryCount.PHASE_OPENING,
                    scope=PeriodInventoryCount.SCOPE_WAREHOUSE,
                    warehouse_id=sc.warehouse_id,
                    product_id=sc.product_id,
                    defaults={
                        'department_id': None,
                        'prep_item_id': None,
                        'quantity': sc.quantity,
                        'unit': sc.unit,
                        'source': PeriodInventoryCount.SOURCE_CARRIED,
                        'counted_by': user,
                        'notes': sc.notes,
                    },
                )
            carried += 1

        closing_modes = PeriodWarehouseAuditMode.objects.filter(
            period=source_period,
            phase=PeriodInventoryCount.PHASE_CLOSING,
        )
        for cm in closing_modes:
            PeriodWarehouseAuditMode.objects.update_or_create(
                period=target_period,
                phase=PeriodInventoryCount.PHASE_OPENING,
                warehouse_id=cm.warehouse_id,
                defaults={
                    'use_physical_count': cm.use_physical_count,
                    'adjustment_voucher': None,
                },
            )

    return carried


class _PlannedAdjustmentLine(TypedDict):
    product: Product
    stock_item: StockItem | None
    unit: Unit
    delta: Decimal


def apply_warehouse_closing_adjustment(period, warehouse, user) -> WarehouseVoucher | None:
    """Create and finalize an adjustment voucher matching physical closing counts vs system closing stock."""
    if period is None or warehouse is None:
        raise ValidationError('دوره و انبار هر دو الزامی هستند.')
    if period.status == ReconciliationPeriod.STATUS_FINALIZED:
        raise ValidationError('دوره نهایی‌شده قابل تغییر نیست.')
    if period.cafe_id != warehouse.cafe_id:
        raise ValidationError('انبار انتخاب‌شده متعلق به کافهٔ این دوره نیست.')
    if user is None:
        raise ValidationError('کاربر تأییدکننده برای صدور حواله تعدیل الزامی است.')

    with transaction.atomic():
        mode = (
            PeriodWarehouseAuditMode.objects.select_for_update(of=('self',))
            .select_related('adjustment_voucher')
            .filter(
                period=period,
                phase=PeriodInventoryCount.PHASE_CLOSING,
                warehouse=warehouse,
            )
            .first()
        )
        if not mode or not mode.use_physical_count:
            raise ValidationError('انبارگردانی فیزیکی پایان دوره برای این انبار فعال نیست.')
        if mode.adjustment_voucher_id:
            adj_v = mode.adjustment_voucher
            if adj_v and adj_v.status not in ('cancelled', 'reversed') and adj_v.reversed_at is None:
                raise ValidationError('برای این انبار در این دوره قبلاً حواله تعدیل فعال صادر شده است.')

        physical_counts = list(
            PeriodInventoryCount.objects.filter(
                period=period,
                phase=PeriodInventoryCount.PHASE_CLOSING,
                scope=PeriodInventoryCount.SCOPE_WAREHOUSE,
                warehouse=warehouse,
                product__isnull=False,
            ).select_related('product', 'product__unit')
        )
        if not physical_counts:
            return None

        end_dt = _end_of_day(period.period_end)
        system_stock = get_warehouse_stock_as_of(
            period.cafe,
            end_dt,
            warehouse_ids=[warehouse.id],
            strict_before=False,
        )

        product_ids = [c.product_id for c in physical_counts if c.product_id]
        stock_items_map = {
            si.product_id: si
            for si in StockItem.objects.filter(
                warehouse=warehouse,
                product_id__in=product_ids,
            ).select_related('unit', 'product__unit')
        }
        cafe_units_by_name = {
            u.name.strip(): u
            for u in Unit.objects.filter(cafe=period.cafe)
            if u.name
        }

        planned_lines: list[_PlannedAdjustmentLine] = []
        for count in physical_counts:
            product = count.product
            if product is None:
                continue
            si = stock_items_map.get(product.id)
            unit_obj = (si.unit if (si and si.unit_id) else None) or product.unit
            stock_unit_name = (unit_obj.name if unit_obj else (product.smallest_unit or '')).strip()
            if unit_obj is None and stock_unit_name:
                unit_obj = cafe_units_by_name.get(stock_unit_name)
            if unit_obj is None:
                raise ValidationError(
                    f'واحد موجودی برای کالای «{product.name}» در انبار «{warehouse.name}» تعریف نشده است.'
                )

            count_unit = (count.unit or '').strip() or stock_unit_name
            if count_unit and stock_unit_name and not units_are_compatible(count_unit, stock_unit_name):
                raise ValidationError(
                    f'واحد شمارش «{count_unit}» با واحد انبار «{stock_unit_name}» برای کالای «{product.name}» سازگار نیست.'
                )

            qty_factor, _ = unit_conversion_factor(count_unit, stock_unit_name)
            physical_in_stock_unit = _q_qty(Decimal(str(count.quantity or 0)) * qty_factor)
            system_in_stock_unit = _q_qty(system_stock.get((warehouse.id, product.id), _ZERO))
            delta = _q_qty(physical_in_stock_unit - system_in_stock_unit)
            if delta == _ZERO:
                continue

            planned_lines.append({
                'product': product,
                'stock_item': si,
                'unit': unit_obj,
                'delta': delta,
            })

        if not planned_lines:
            return None

        now = timezone.now()
        voucher = WarehouseVoucher(
            cafe=period.cafe,
            voucher_type='adjustment',
            source_warehouse=warehouse,
            status='approved',
            requires_approval=True,
            approver=user,
            approved_at=now,
            created_by=user,
            date=end_dt,
            description=f'تعدیل انبارگردانی پایان دوره «{period.title}» - انبار «{warehouse.name}»',
        )
        save_voucher_with_number(voucher, cafe_id=period.cafe_id, voucher_type='adjustment')

        for line in planned_lines:
            si = line['stock_item']
            if si is None and line['delta'] > _ZERO:
                si = StockItem.objects.create(
                    warehouse=warehouse,
                    product=line['product'],
                    unit=line['unit'],
                    quantity=_ZERO,
                )
            WarehouseVoucherItem.objects.create(
                voucher=voucher,
                product=line['product'],
                stock_item=si,
                unit=line['unit'],
                base_quantity=line['delta'],
                unit_price=_ZERO,
                description=f'تعدیل انبارگردانی دوره {period.title}',
            )

        finalize_voucher(voucher, finalized_by=user)
        voucher.refresh_from_db()
        mode.adjustment_voucher = voucher
        mode.save(update_fields=['adjustment_voucher'])

    return voucher


def _product_canonical_unit(product: Product, kuker_raw_unit: str = '', stock_unit_name: str = '') -> str:
    if product.smallest_unit:
        return smallest_unit_of(product.smallest_unit) or product.smallest_unit.strip()
    if product.unit_id and product.unit and product.unit.name:
        return smallest_unit_of(product.unit.name) or product.unit.name.strip()
    if kuker_raw_unit:
        return smallest_unit_of(kuker_raw_unit) or kuker_raw_unit.strip()
    if stock_unit_name:
        return smallest_unit_of(stock_unit_name) or stock_unit_name.strip()
    return 'عدد'


def _convert_qty_to_canonical(qty, src_unit: str, canonical_unit: str) -> tuple[Decimal, bool]:
    """Convert ``qty`` from ``src_unit`` to ``canonical_unit``.

    Returns ``(converted_qty, is_mismatch)``.
    """
    qty_dec = Decimal(str(qty or 0))
    src = (src_unit or '').strip()
    dst = (canonical_unit or '').strip()
    if not src or not dst:
        return qty_dec, False
    if not units_are_compatible(src, dst):
        return _ZERO, True
    smallest_qty, _ = convert_quantity_to_smallest_unit(qty_dec, src)
    if smallest_qty is not None:
        qty_factor, _ = unit_conversion_factor(smallest_unit_of(src) or src, dst)
        return smallest_qty * qty_factor, False
    qty_factor, _ = unit_conversion_factor(src, dst)
    return qty_dec * qty_factor, False


def _add_warning(warnings_list: list[str], seen_set: set[str], msg: str) -> None:
    if msg and msg not in seen_set:
        seen_set.add(msg)
        warnings_list.append(msg)


def compute_reconciliation_report(
    period: ReconciliationPeriod,
    *,
    section_id=None,
    category_id=None,
    search='',
    only_recipe_items: bool = False,
) -> dict:
    """Compute cafe-wide and per-section consumption, waste, non-recipe separation, and warehouse variance."""
    cafe = period.cafe
    start_dt = _start_of_day(period.period_start)
    end_dt = _end_of_day(period.period_end)

    warnings: list[str] = []
    seen_warnings: set[str] = set()

    # 1) Core cafe entities (bulk queries)
    departments = list(Department.objects.filter(cafe=cafe).order_by('name'))
    dept_map: dict[int, Department] = {d.id: d for d in departments}
    dept_by_name: dict[str, int] = {d.name.strip(): d.id for d in departments if d.name}
    dept_by_warehouse_id: dict[int, int] = {
        d.warehouse_id: d.id for d in departments if d.warehouse_id
    }

    warehouses = list(Warehouse.objects.filter(cafe=cafe).order_by('name'))
    wh_map: dict[int, Warehouse] = {w.id: w for w in warehouses}

    menu_sections = list(
        MenuSection.objects.filter(cafe=cafe).select_related('department')
    )
    menu_section_map: dict[int, MenuSection] = {ms.id: ms for ms in menu_sections}

    categories = list(Category.objects.filter(cafe=cafe).select_related('parent'))

    # 2) Warehouse system stock (opening strict_before=True, closing strict_before=False)
    wh_sys_opening_raw = get_warehouse_stock_as_of(cafe, start_dt, strict_before=True)
    wh_sys_closing_raw = get_warehouse_stock_as_of(cafe, end_dt, strict_before=False)

    stock_items = list(
        StockItem.objects.filter(
            warehouse__cafe=cafe,
            warehouse__isnull=False,
            product__isnull=False,
        ).select_related('unit', 'product', 'warehouse')
    )
    stock_item_unit_map: dict[tuple[int, int], str] = {}
    for si in stock_items:
        if si.warehouse_id is None:
            continue
        u_name = (si.unit.name if (si.unit_id and si.unit) else '') or ''
        stock_item_unit_map[(si.warehouse_id, si.product_id)] = u_name.strip()

    # 3) Period inventory counts & warehouse audit modes
    counts = list(
        PeriodInventoryCount.objects.filter(period=period)
        .select_related('department', 'warehouse', 'product__unit', 'prep_item')
    )
    audit_modes = list(
        PeriodWarehouseAuditMode.objects.filter(period=period)
        .select_related('warehouse', 'adjustment_voucher')
    )
    audit_mode_map: dict[tuple[int, str], PeriodWarehouseAuditMode] = {
        (m.warehouse_id, m.phase): m for m in audit_modes
    }

    # 4) Period vouchers (finalized or reversed after end_dt) + post-period edit/reverse reconstruction
    candidate_vouchers = list(
        WarehouseVoucher.objects.filter(
            cafe=cafe,
            reverses__isnull=True,
            status__in=('finalized', 'reversed'),
            date__gte=start_dt,
            date__lte=end_dt,
        )
        .filter(Q(reversed_at__isnull=True) | Q(reversed_at__gt=end_dt))
        .select_related(
            'department',
            'source_warehouse',
            'destination_warehouse',
            'created_by__department',
        )
        .order_by('date', 'id')
    )
    cand_v_ids = [v.id for v in candidate_vouchers]

    initial_tx_min_created: dict[int, datetime] = {}
    post_end_edit_txs_by_v: dict[int, list[StockTransaction]] = defaultdict(list)
    if cand_v_ids:
        for tx in (
            StockTransaction.objects.filter(
                voucher_id__in=cand_v_ids,
                reference_type__in=('warehouse_voucher', 'warehouse_voucher_edit'),
            )
            .select_related(
                'stock_item__product__category__parent',
                'stock_item__product__unit',
                'stock_item__warehouse',
                'stock_item__unit',
                'unit',
            )
            .order_by('created_at', 'id')
        ):
            if tx.voucher_id is None:
                continue
            tx_dt = _ensure_aware_dt(tx.created_at) if tx.created_at is not None else end_dt
            if tx.reference_type == 'warehouse_voucher':
                prev_dt = initial_tx_min_created.get(tx.voucher_id)
                if prev_dt is None or tx_dt < prev_dt:
                    initial_tx_min_created[tx.voucher_id] = tx_dt
            elif tx.reference_type == 'warehouse_voucher_edit' and tx_dt > end_dt:
                post_end_edit_txs_by_v[tx.voucher_id].append(tx)

    included_vouchers: list[WarehouseVoucher] = []
    post_period_edited_vids: set[int] = set()
    for v in candidate_vouchers:
        init_dt = initial_tx_min_created.get(v.id)
        has_init_in_period = init_dt is not None and init_dt <= end_dt
        if v.reversed_at is not None and _ensure_aware_dt(v.reversed_at) > end_dt:
            if not has_init_in_period:
                continue
            _add_warning(
                warnings,
                seen_warnings,
                f'حواله #{v.voucher_number} پس از پایان دوره برگشت خورده است؛ محاسبات بر اساس وضعیت پایان دوره بازسازی شد.',
            )
        if v.id in post_end_edit_txs_by_v and has_init_in_period:
            post_period_edited_vids.add(v.id)
            _add_warning(
                warnings,
                seen_warnings,
                f'حواله #{v.voucher_number} پس از پایان دوره ویرایش شده است؛ محاسبات بر اساس وضعیت پایان دوره بازسازی شد.',
            )
        included_vouchers.append(v)

    included_v_ids = [v.id for v in included_vouchers]
    voucher_items = (
        list(
            WarehouseVoucherItem.objects.filter(
                voucher_id__in=included_v_ids,
                base_quantity__gt=0,
            )
            .select_related(
                'voucher__department',
                'voucher__source_warehouse',
                'voucher__destination_warehouse',
                'voucher__created_by__department',
                'product__category__parent',
                'product__unit',
                'stock_item__product__category__parent',
                'stock_item__product__unit',
                'stock_item__warehouse',
                'stock_item__unit',
                'unit',
            )
            .order_by('voucher__date', 'id')
        )
        if included_v_ids
        else []
    )

    # 5) Non-voucher StockTransactions (in + out)
    non_voucher_in_txs = list(
        StockTransaction.objects.filter(
            stock_item__warehouse__cafe=cafe,
            transaction_type='in',
            voucher__isnull=True,
            created_at__gte=start_dt,
            created_at__lte=end_dt,
        )
        .exclude(reference_type__in=('officer_assignment_reopen', 'warehouse_voucher', 'warehouse_voucher_edit'))
        .select_related(
            'stock_item__product__category__parent',
            'stock_item__product__unit',
            'stock_item__warehouse',
            'stock_item__unit',
            'unit',
            'created_by__department',
        )
        .order_by('created_at', 'id')
    )

    non_voucher_out_txs = list(
        StockTransaction.objects.filter(
            stock_item__warehouse__cafe=cafe,
            transaction_type='out',
            voucher__isnull=True,
            created_at__gte=start_dt,
            created_at__lte=end_dt,
        )
        .exclude(reference_type__in=('warehouse_voucher', 'warehouse_voucher_edit'))
        .select_related(
            'stock_item__product__category__parent',
            'stock_item__product__unit',
            'stock_item__warehouse',
            'stock_item__unit',
            'unit',
            'created_by__department',
        )
        .prefetch_related('stock_item__product__departments')
        .order_by('created_at', 'id')
    )

    # Neutralize officer_assignment_reopen scoped to created_at <= end_dt (FIFO pairing),
    # and treat in-period reopens of pre-period officer_assignments as cafe inflows.
    oa_ref_ids = {
        tx.reference_id
        for tx in non_voucher_out_txs
        if tx.reference_type == 'officer_assignment' and tx.reference_id
    }
    in_period_reopen_txs = list(
        StockTransaction.objects.filter(
            stock_item__warehouse__cafe=cafe,
            transaction_type='in',
            voucher__isnull=True,
            reference_type='officer_assignment_reopen',
            created_at__gte=start_dt,
            created_at__lte=end_dt,
        )
        .select_related(
            'stock_item__product__category__parent',
            'stock_item__product__unit',
            'stock_item__warehouse',
            'stock_item__unit',
            'unit',
            'created_by__department',
        )
        .order_by('created_at', 'id')
    )
    all_oa_check_ref_ids = set(oa_ref_ids) | {
        tx.reference_id for tx in in_period_reopen_txs if tx.reference_id
    }

    neutralized_tx_ids: set[int] = set()
    neutralized_reopen_ids: set[int] = set()
    fully_reopened_item_ids: set[int] = set()
    if all_oa_check_ref_ids:
        oa_outs_by_ref: dict[int, list[tuple[int, datetime]]] = defaultdict(list)
        for tx_id, ref_id, c_at in (
            StockTransaction.objects.filter(
                stock_item__warehouse__cafe=cafe,
                transaction_type='out',
                reference_type='officer_assignment',
                reference_id__in=all_oa_check_ref_ids,
                created_at__lte=end_dt,
            )
            .order_by('created_at', 'id')
            .values_list('id', 'reference_id', 'created_at')
        ):
            if ref_id is None:
                continue
            oa_outs_by_ref[ref_id].append(
                (tx_id, _ensure_aware_dt(c_at) if c_at is not None else end_dt)
            )

        oa_reopens_by_ref: dict[int, list[tuple[int, datetime]]] = defaultdict(list)
        for tx_id, ref_id, c_at in (
            StockTransaction.objects.filter(
                stock_item__warehouse__cafe=cafe,
                transaction_type='in',
                reference_type='officer_assignment_reopen',
                reference_id__in=all_oa_check_ref_ids,
                created_at__lte=end_dt,
            )
            .order_by('created_at', 'id')
            .values_list('id', 'reference_id', 'created_at')
        ):
            if ref_id is None:
                continue
            oa_reopens_by_ref[ref_id].append(
                (tx_id, _ensure_aware_dt(c_at) if c_at is not None else end_dt)
            )

        for ref_id in all_oa_check_ref_ids:
            outs_list = oa_outs_by_ref.get(ref_id, [])
            reopens_list = oa_reopens_by_ref.get(ref_id, [])
            for (out_id, out_dt), (reopen_id, reopen_dt) in zip(outs_list, reopens_list):
                if out_dt >= start_dt:
                    neutralized_tx_ids.add(out_id)
                    if reopen_dt >= start_dt:
                        neutralized_reopen_ids.add(reopen_id)

        if oa_ref_ids:
            post_end_reopen_ref_ids = set(
                StockTransaction.objects.filter(
                    stock_item__warehouse__cafe=cafe,
                    reference_type='officer_assignment_reopen',
                    reference_id__in=oa_ref_ids,
                    created_at__gt=end_dt,
                ).values_list('reference_id', flat=True)
            )
            oa_fallback_ids = oa_ref_ids - post_end_reopen_ref_ids
            if oa_fallback_ids:
                active_oa_item_ids = set(
                    OfficerAssignment.objects.filter(
                        item_id__in=oa_fallback_ids,
                        target_role='warehouse',
                    )
                    .exclude(status='reopened')
                    .values_list('item_id', flat=True)
                )
                all_oa_item_ids = set(
                    OfficerAssignment.objects.filter(
                        item_id__in=oa_fallback_ids,
                        target_role='warehouse',
                    ).values_list('item_id', flat=True)
                )
                fully_reopened_item_ids.update(all_oa_item_ids - active_oa_item_ids)

    pre_period_reopen_in_txs = [
        tx for tx in in_period_reopen_txs if tx.id not in neutralized_reopen_ids
    ]

    active_out_txs = [
        tx
        for tx in non_voucher_out_txs
        if tx.id not in neutralized_tx_ids
        and not (tx.reference_type == 'officer_assignment' and tx.reference_id in fully_reopened_item_ids)
    ]

    # Bulk load reference models for active_out_txs
    pi_ids = {
        tx.reference_id
        for tx in active_out_txs
        if tx.reference_type in ('officer_assignment', 'purchase_item') and tx.reference_id
    }
    wh_req_ids = {
        tx.reference_id
        for tx in active_out_txs
        if tx.reference_type == 'warehouse_request' and tx.reference_id
    }
    sreq_ids = {
        tx.reference_id
        for tx in active_out_txs
        if tx.reference_type == 'stock_request' and tx.reference_id
    }

    pi_map = (
        {
            pi.id: pi
            for pi in PurchaseItem.objects.filter(id__in=pi_ids).select_related('request__user__department')
        }
        if pi_ids
        else {}
    )
    wh_req_map = (
        {
            wr.id: wr
            for wr in WarehouseRequest.objects.filter(id__in=wh_req_ids).select_related('user__department')
        }
        if wh_req_ids
        else {}
    )
    sreq_map = (
        {
            sr.id: sr
            for sr in StockRequest.objects.filter(id__in=sreq_ids).select_related(
                'purchase_item__request__user__department',
                'requested_by__department',
            )
        }
        if sreq_ids
        else {}
    )

    # 6) COGS menu sales + MenuGraph
    sold_dict: dict[str, Decimal] = {}
    if period.cogs_report_id:
        for item_id, qty in (
            CogsReportLine.objects.filter(report_id=period.cogs_report_id, report__cafe=cafe, qty__gt=0)
            .values_list('item_id', 'qty')
        ):
            sold_dict[str(item_id)] = Decimal(str(qty))

    cogs_result = compute_cogs(sold_dict, cafe=cafe)
    graph = cogs_result['graph']
    unit_cons_cache: dict = {}
    for w in cogs_result.get('warnings') or []:
        _add_warning(warnings, seen_warnings, w)

    # Products used in any recipe of this cafe
    recipe_product_ids: set[int] = set(
        KukerRecipeLine.objects.filter(
            item__cafe=cafe,
            material__product_id__isnull=False,
        ).values_list('material__product_id', flat=True)
    )
    kuker_raw_unit_by_product: dict[int, str] = {}
    for it in graph.items.values():
        pid = it.get('product_id')
        if pid and it.get('kind') == KukerItem.KIND_RAW and it.get('out_unit'):
            kuker_raw_unit_by_product[pid] = (it.get('out_unit') or '').strip()

    # Collect all referenced product IDs (including cafe products + any legacy cafe=None products referenced in cafe's data)
    referenced_pids: set[int] = set()
    for (_wh_id, pid) in wh_sys_opening_raw:
        referenced_pids.add(pid)
    for (_wh_id, pid) in wh_sys_closing_raw:
        referenced_pids.add(pid)
    for si in stock_items:
        referenced_pids.add(si.product_id)
    for c in counts:
        if c.product_id:
            referenced_pids.add(c.product_id)
    for vi in voucher_items:
        pid = vi.product_id or (vi.stock_item.product_id if vi.stock_item_id and vi.stock_item else None)
        if pid:
            referenced_pids.add(pid)
    for vid in post_period_edited_vids:
        for tx in post_end_edit_txs_by_v.get(vid, []):
            if tx.stock_item_id and tx.stock_item and tx.stock_item.product_id:
                referenced_pids.add(tx.stock_item.product_id)
    for tx in non_voucher_in_txs:
        if tx.stock_item_id and tx.stock_item and tx.stock_item.product_id:
            referenced_pids.add(tx.stock_item.product_id)
    for tx in pre_period_reopen_in_txs:
        if tx.stock_item_id and tx.stock_item and tx.stock_item.product_id:
            referenced_pids.add(tx.stock_item.product_id)
    for tx in active_out_txs:
        if tx.stock_item_id and tx.stock_item and tx.stock_item.product_id:
            referenced_pids.add(tx.stock_item.product_id)

    # Also expand prep counts & dish sales to discover raw product IDs
    expanded_prep_counts: list[dict] = []
    for c in counts:
        if c.scope == PeriodInventoryCount.SCOPE_SECTION and c.prep_item is not None:
            prep_key = str(c.prep_item.id)
            prep_graph_item = graph.items.get(prep_key)
            prep_name = prep_graph_item['name'] if prep_graph_item else c.prep_item.name
            prep_out_unit = ((prep_graph_item.get('out_unit') if prep_graph_item else c.prep_item.out_unit) or '').strip()
            count_unit = (c.unit or '').strip() or prep_out_unit

            if prep_graph_item is None:
                _add_warning(
                    warnings,
                    seen_warnings,
                    f'آیتم نیمه‌آماده «{prep_name}» در گراف رسپی یافت نشد و باز نشد.',
                )
                continue

            if count_unit and prep_out_unit and not units_are_compatible(count_unit, prep_out_unit):
                _add_warning(
                    warnings,
                    seen_warnings,
                    f'واحد شمارش «{count_unit}» برای نیمه‌آماده «{prep_name}» با واحد خروجی «{prep_out_unit}» سازگار نیست.',
                )
                continue

            qty_in_out_unit = _convert_qty_between_units(c.quantity, count_unit, prep_out_unit) if (count_unit and prep_out_unit) else Decimal(str(c.quantity or 0))
            cons = graph.unit_consumption(prep_key, unit_cons_cache)
            for w in cons.get('warn') or []:
                _add_warning(warnings, seen_warnings, w)

            for (mkey, line_unit), (qty_per_out_unit, _cost_per) in cons['raw'].items():
                mat = graph.items.get(mkey)
                if mat is None:
                    continue
                raw_pid = mat.get('product_id')
                raw_qty = qty_per_out_unit * qty_in_out_unit
                if not raw_pid:
                    if raw_qty:
                        _add_warning(
                            warnings,
                            seen_warnings,
                            f'ماده اولیه «{mat["name"]}» در نیمه‌آماده «{prep_name}» به کالای انبار متصل نیست.',
                        )
                    continue
                referenced_pids.add(raw_pid)
                expanded_prep_counts.append({
                    'count': c,
                    'prep_name': prep_name,
                    'prep_unit': count_unit,
                    'prep_out_unit': prep_out_unit,
                    'qty_in_out_unit': qty_in_out_unit,
                    'product_id': raw_pid,
                    'raw_qty': raw_qty,
                    'raw_unit': line_unit,
                })

    dish_raw_entries: list[dict] = []
    for dish_row in cogs_result.get('dishes') or []:
        sold_qty = Decimal(str(dish_row.get('qty') or 0))
        if sold_qty <= 0:
            continue
        dish_item = dish_row['item']
        dish_key = dish_row['key']
        menu_sec_id = dish_item.get('section_id')
        menu_sec = menu_section_map.get(menu_sec_id) if menu_sec_id else None
        dept_id = menu_sec.department_id if (menu_sec and menu_sec.department_id in dept_map) else None

        cons = graph.unit_consumption(dish_key, unit_cons_cache)
        for (mkey, line_unit), (qty_per_dish, _cost_per) in cons['raw'].items():
            mat = graph.items.get(mkey)
            if mat is None:
                continue
            raw_pid = mat.get('product_id')
            raw_qty = qty_per_dish * sold_qty
            if not raw_pid:
                if raw_qty:
                    _add_warning(
                        warnings,
                        seen_warnings,
                        f'ماده اولیه «{mat["name"]}» در غذای «{dish_item["name"]}» به کالای انبار متصل نیست.',
                    )
                continue
            referenced_pids.add(raw_pid)
            dish_raw_entries.append({
                'dish_name': dish_item['name'],
                'menu_section_id': menu_sec.id if menu_sec else None,
                'menu_section_name': menu_sec.name if menu_sec else 'بدون بخش منو',
                'department_id': dept_id,
                'product_id': raw_pid,
                'raw_qty': raw_qty,
                'raw_unit': line_unit,
            })

    # Load all products (cafe's products + any referenced legacy products)
    products_qs = (
        Product.objects.filter(Q(cafe=cafe) | Q(id__in=referenced_pids))
        .select_related('category__parent', 'unit')
        .prefetch_related('departments')
        .order_by('name')
    )
    product_map: dict[int, Product] = {p.id: p for p in products_qs}

    # Determine canonical smallest unit & non-recipe flag & pricing per product
    pricing_raw_map = _build_product_pricing_map(product_map.values(), cafe=cafe)

    prod_canonical_unit: dict[int, str] = {}
    prod_unit_price: dict[int, Decimal] = {}
    prod_has_price: dict[int, bool] = {}
    prod_is_non_recipe: dict[int, bool] = {}
    prod_cat_info: dict[int, tuple[int | None, str, int | None]] = {}
    prod_mismatches: dict[int, list[str]] = defaultdict(list)

    for pid, prod_entry in product_map.items():
        # Find a representative stock_item unit if product has none
        rep_stock_unit = ''
        for (_wh_id, p_id), su in stock_item_unit_map.items():
            if p_id == pid and su:
                rep_stock_unit = su
                break
        canon_u = _product_canonical_unit(
            prod_entry,
            kuker_raw_unit=kuker_raw_unit_by_product.get(pid, ''),
            stock_unit_name=rep_stock_unit,
        )
        prod_canonical_unit[pid] = canon_u

        cat = prod_entry.category
        if cat:
            cat_name = f'{cat.parent.name} / {cat.name}' if cat.parent else cat.name
            prod_cat_info[pid] = (cat.id, cat_name, cat.parent_id)
            requires_recipe = bool(cat.requires_recipe)
        else:
            prod_cat_info[pid] = (None, 'بدون دسته‌بندی', None)
            requires_recipe = False

        prod_is_non_recipe[pid] = (not requires_recipe) and (pid not in recipe_product_ids)

        p_info = pricing_raw_map.get(pid) or {}
        if p_info.get('has_price') and p_info.get('price_Basis_amount') is not None:
            basis_unit = (p_info.get('basis_unit') or '').strip()
            basis_price = Decimal(str(p_info['price_Basis_amount']))
            if basis_unit and canon_u and not units_are_compatible(basis_unit, canon_u):
                prod_unit_price[pid] = _ZERO
                prod_has_price[pid] = False
                msg = (
                    f'واحد قیمت «{basis_unit}» با واحد استاندارد «{canon_u}» '
                    f'برای کالای «{prod_entry.name}» سازگار نیست.'
                )
                prod_mismatches[pid].append(msg)
                _add_warning(warnings, seen_warnings, msg)
            else:
                _, price_factor = unit_conversion_factor(basis_unit, canon_u)
                prod_unit_price[pid] = basis_price * price_factor
                prod_has_price[pid] = True
        else:
            prod_unit_price[pid] = _ZERO
            prod_has_price[pid] = False

    def convert_for_product(pid: int, qty, src_unit: str, context_label: str = '') -> Decimal:
        canon_u = prod_canonical_unit.get(pid, '')
        conv_qty, mismatch = _convert_qty_to_canonical(qty, src_unit, canon_u)
        if mismatch:
            prod = product_map.get(pid)
            pname = prod.name if prod else f'#{pid}'
            msg = (
                f'واحد «{src_unit}» در {context_label or "محاسبات"} '
                f'با واحد استاندارد «{canon_u}» برای کالای «{pname}» سازگار نیست.'
            )
            if msg not in prod_mismatches[pid]:
                prod_mismatches[pid].append(msg)
            _add_warning(warnings, seen_warnings, msg)
        return conv_qty

    # 7) Warehouse-level opening/closing/variance calculation
    wh_count_lookup: dict[tuple[int, str, int], PeriodInventoryCount] = {}
    section_raw_counts: dict[tuple[int, str, int], Decimal] = defaultdict(lambda: _ZERO)
    active_products_set: set[int] = set()

    for c in counts:
        if c.scope == PeriodInventoryCount.SCOPE_WAREHOUSE and c.warehouse_id and c.product_id:
            wh_count_lookup[(c.warehouse_id, c.phase, c.product_id)] = c
            active_products_set.add(c.product_id)
        elif c.scope == PeriodInventoryCount.SCOPE_SECTION and c.department_id and c.product_id:
            prod = product_map.get(c.product_id)
            default_u = (
                (prod.smallest_unit if prod and prod.smallest_unit else '')
                or (prod.unit.name if prod and prod.unit_id and prod.unit else '')
                or prod_canonical_unit.get(c.product_id, '')
            )
            src_u = (c.unit or '').strip() or default_u
            qty_conv = convert_for_product(
                c.product_id, c.quantity, src_u, f'شمارش سکشن'
            )
            section_raw_counts[(c.department_id, c.phase, c.product_id)] += qty_conv
            active_products_set.add(c.product_id)

    warehouses_report: list[dict] = []
    any_physical_warehouse_mode = False

    wh_opening_by_prod: dict[int, Decimal] = defaultdict(lambda: _ZERO)
    wh_sys_closing_by_prod: dict[int, Decimal] = defaultdict(lambda: _ZERO)
    wh_phys_closing_by_prod: dict[int, Decimal] = {}
    wh_eff_closing_by_prod: dict[int, Decimal] = defaultdict(lambda: _ZERO)
    wh_variance_by_prod: dict[int, Decimal] = defaultdict(lambda: _ZERO)

    for wh in warehouses:
        open_mode_obj = audit_mode_map.get((wh.id, PeriodInventoryCount.PHASE_OPENING))
        close_mode_obj = audit_mode_map.get((wh.id, PeriodInventoryCount.PHASE_CLOSING))
        opening_mode = 'physical' if (open_mode_obj and open_mode_obj.use_physical_count) else 'system'
        closing_mode = 'physical' if (close_mode_obj and close_mode_obj.use_physical_count) else 'system'
        if opening_mode == 'physical' or closing_mode == 'physical':
            any_physical_warehouse_mode = True

        wh_pids: set[int] = set()
        for (w_id, p_id) in wh_sys_opening_raw:
            if w_id == wh.id:
                wh_pids.add(p_id)
        for (w_id, p_id) in wh_sys_closing_raw:
            if w_id == wh.id:
                wh_pids.add(p_id)
        for (w_id, _ph, p_id) in wh_count_lookup:
            if w_id == wh.id:
                wh_pids.add(p_id)
        for (w_id, p_id) in stock_item_unit_map:
            if w_id == wh.id:
                wh_pids.add(p_id)

        wh_items_rows: list[dict] = []
        for pid in sorted(wh_pids, key=lambda p: product_map[p].name if p in product_map else ''):
            prod = product_map.get(pid)
            if prod is None:
                continue
            canon_u = prod_canonical_unit[pid]
            stock_u = (
                stock_item_unit_map.get((wh.id, pid))
                or (prod.unit.name if prod.unit_id and prod.unit else '')
                or canon_u
            ).strip()
            u_price = prod_unit_price[pid]

            sys_open_raw = wh_sys_opening_raw.get((wh.id, pid), _ZERO)
            sys_close_raw = wh_sys_closing_raw.get((wh.id, pid), _ZERO)
            sys_open_qty = convert_for_product(pid, sys_open_raw, stock_u, f'موجودی اول دوره انبار {wh.name}')
            sys_close_qty = convert_for_product(pid, sys_close_raw, stock_u, f'موجودی آخر دوره انبار {wh.name}')

            phys_open_count = wh_count_lookup.get((wh.id, PeriodInventoryCount.PHASE_OPENING, pid))
            phys_open_qty = None
            if phys_open_count is not None:
                c_unit = (phys_open_count.unit or '').strip() or stock_u
                phys_open_qty = convert_for_product(
                    pid, phys_open_count.quantity, c_unit, f'شمارش اول دوره انبار {wh.name}'
                )

            phys_close_count = wh_count_lookup.get((wh.id, PeriodInventoryCount.PHASE_CLOSING, pid))
            phys_close_qty = None
            if phys_close_count is not None:
                c_unit = (phys_close_count.unit or '').strip() or stock_u
                phys_close_qty = convert_for_product(
                    pid, phys_close_count.quantity, c_unit, f'شمارش آخر دوره انبار {wh.name}'
                )

            eff_open_qty = (
                phys_open_qty if (opening_mode == 'physical' and phys_open_qty is not None) else sys_open_qty
            )
            eff_close_qty = (
                phys_close_qty if (closing_mode == 'physical' and phys_close_qty is not None) else sys_close_qty
            )
            var_qty = (
                eff_close_qty - sys_close_qty
                if (closing_mode == 'physical' and phys_close_qty is not None)
                else _ZERO
            )
            var_cost = _q_cost(var_qty * u_price)

            wh_opening_by_prod[pid] += eff_open_qty
            wh_sys_closing_by_prod[pid] += sys_close_qty
            wh_eff_closing_by_prod[pid] += eff_close_qty
            wh_variance_by_prod[pid] += var_qty
            if phys_close_qty is not None:
                wh_phys_closing_by_prod[pid] = wh_phys_closing_by_prod.get(pid, _ZERO) + phys_close_qty

            if any(
                v != _ZERO
                for v in (sys_open_qty, sys_close_qty, eff_open_qty, eff_close_qty)
            ) or phys_open_qty is not None or phys_close_qty is not None:
                active_products_set.add(pid)

            wh_items_rows.append({
                'product_id': pid,
                'product_name': prod.name,
                'unit': canon_u,
                'stock_unit': stock_u,
                'unit_price': u_price,
                'system_opening_qty': _q_qty(sys_open_qty),
                'physical_opening_qty': _q_qty(phys_open_qty) if phys_open_qty is not None else None,
                'effective_opening_qty': _q_qty(eff_open_qty),
                'system_closing_qty': _q_qty(sys_close_qty),
                'physical_closing_qty': _q_qty(phys_close_qty) if phys_close_qty is not None else None,
                'effective_closing_qty': _q_qty(eff_close_qty),
                'variance_qty': _q_qty(var_qty),
                'variance_cost': var_cost,
                'unit_mismatch': bool(prod_mismatches.get(pid)),
            })

        adj_v = close_mode_obj.adjustment_voucher if close_mode_obj else None
        is_active_adj = bool(
            adj_v and adj_v.status not in ('cancelled', 'reversed') and adj_v.reversed_at is None
        )
        warehouses_report.append({
            'warehouse_id': wh.id,
            'warehouse_name': wh.name,
            'opening_mode': opening_mode,
            'closing_mode': closing_mode,
            'adjustment_voucher_id': adj_v.id if (adj_v is not None and is_active_adj) else None,
            'adjustment_voucher_number': adj_v.voucher_number if (adj_v is not None and is_active_adj) else None,
            'items': wh_items_rows,
        })

    # 8) Prep expansion aggregation
    section_prep_counts: dict[tuple[int, str, int], Decimal] = defaultdict(lambda: _ZERO)
    prep_sources_by_prod: dict[int, list[dict]] = defaultdict(list)
    prep_sources_by_sec_prod: dict[tuple[int, int], list[dict]] = defaultdict(list)

    for item in expanded_prep_counts:
        c = item['count']
        pid = item['product_id']
        canon_u = prod_canonical_unit[pid]
        canon_qty = convert_for_product(
            pid, item['raw_qty'], item['raw_unit'], f'باز کردن نیمه‌آماده «{item["prep_name"]}»'
        )
        section_prep_counts[(c.department_id, c.phase, pid)] += canon_qty
        active_products_set.add(pid)
        dept_obj = dept_map.get(c.department_id)
        src_row = {
            'phase': c.phase,
            'department_id': c.department_id,
            'department_name': dept_obj.name if dept_obj else '—',
            'prep_item_id': c.prep_item_id,
            'prep_item_name': item['prep_name'],
            'prep_qty': _q_qty(c.quantity),
            'prep_unit': item['prep_unit'],
            'prep_qty_in_out_unit': _q_qty(item['qty_in_out_unit']),
            'prep_out_unit': item['prep_out_unit'],
            'raw_qty': _q_qty(canon_qty),
            'raw_unit': canon_u,
        }
        prep_sources_by_prod[pid].append(src_row)
        prep_sources_by_sec_prod[(c.department_id, pid)].append(src_row)

    # 9) Movement streams without double counting
    cafe_inflows_by_prod: dict[int, Decimal] = defaultdict(lambda: _ZERO)
    supplier_returns_by_prod: dict[int, Decimal] = defaultdict(lambda: _ZERO)
    recorded_waste_by_prod: dict[int, Decimal] = defaultdict(lambda: _ZERO)
    direct_sales_by_prod: dict[int, Decimal] = defaultdict(lambda: _ZERO)
    recorded_waste_by_sec_prod: dict[tuple[int, int], Decimal] = defaultdict(lambda: _ZERO)
    direct_sales_by_sec_prod: dict[tuple[int, int], Decimal] = defaultdict(lambda: _ZERO)
    section_inflows_by_sec_prod: dict[tuple[int, int], Decimal] = defaultdict(lambda: _ZERO)
    voucher_details_by_prod: dict[int, list[dict]] = defaultdict(list)

    _VOUCHER_TYPE_LABELS = {
        'receipt': 'رسید ورود',
        'issue': 'حواله خروج به بخش',
        'direct_delivery': 'تحویل مستقیم به بخش',
        'return': 'برگشت به انبار',
        'waste': 'ضایعات',
        'sale': 'فروش مستقیم',
        'transfer': 'انتقال بین انبارها',
        'adjustment': 'تعدیل',
    }

    def _voucher_item_unit_name(vi: WarehouseVoucherItem, prod: Product) -> str:
        if vi.unit_id and vi.unit and vi.unit.name:
            return vi.unit.name.strip()
        if vi.stock_item_id and vi.stock_item and vi.stock_item.unit_id and vi.stock_item.unit:
            return vi.stock_item.unit.name.strip()
        if prod.unit_id and prod.unit and prod.unit.name:
            return prod.unit.name.strip()
        if prod.smallest_unit:
            return prod.smallest_unit.strip()
        return 'عدد'

    def _tx_unit_name(tx: StockTransaction, prod: Product) -> str:
        si = tx.stock_item
        if tx.unit_id and tx.unit and tx.unit.name:
            return tx.unit.name.strip()
        if si and si.unit_id and si.unit and si.unit.name:
            return si.unit.name.strip()
        if prod.unit_id and prod.unit and prod.unit.name:
            return prod.unit.name.strip()
        if prod.smallest_unit:
            return prod.smallest_unit.strip()
        return 'عدد'

    def _resolve_voucher_dept_id(voucher: WarehouseVoucher) -> int | None:
        if voucher.department_id and voucher.department_id in dept_map:
            return voucher.department_id
        if voucher.created_by:
            u_dept_id = getattr(voucher.created_by, 'department_id', None)
            if u_dept_id and u_dept_id in dept_map:
                return u_dept_id
            sec_name = _item_section_name(voucher.created_by)
            if sec_name in dept_by_name:
                return dept_by_name[sec_name]
        if voucher.voucher_type == 'transfer' and voucher.destination_warehouse_id:
            return dept_by_warehouse_id.get(voucher.destination_warehouse_id)
        return None

    def _voucher_move_sign(
        voucher_type: str, tx: StockTransaction | None = None, voucher: WarehouseVoucher | None = None
    ) -> Decimal:
        if voucher_type in ('receipt', 'return', 'adjustment'):
            return Decimal('1')
        if voucher_type in ('issue', 'sale', 'waste'):
            return Decimal('-1')
        if voucher_type == 'transfer' and tx is not None and voucher is not None:
            wh_id = tx.stock_item.warehouse_id if tx.stock_item_id and tx.stock_item else None
            if voucher.source_warehouse_id and wh_id == voucher.source_warehouse_id:
                return Decimal('-1')
            if voucher.destination_warehouse_id and wh_id == voucher.destination_warehouse_id:
                return Decimal('1')
        return Decimal('1')

    def _record_voucher_movement(
        *,
        v: WarehouseVoucher,
        prod: Product,
        si: StockItem | None,
        qty_canon: Decimal,
        raw_qty: Decimal,
        raw_u: str,
        desc: str,
    ) -> None:
        vt = v.voucher_type
        pid = prod.id
        active_products_set.add(pid)
        cost_val = _q_cost(qty_canon * prod_unit_price[pid])

        wh_obj = (
            v.destination_warehouse
            if vt in ('receipt', 'direct_delivery')
            else (v.source_warehouse or (si.warehouse if si else None))
        )
        dept_id = (
            v.department_id if (v.department_id and v.department_id in dept_map) else None
        ) if vt in ('waste', 'sale', 'return') else _resolve_voucher_dept_id(v)
        dept_obj = dept_map.get(dept_id) if dept_id else None

        if vt in ('receipt', 'direct_delivery'):
            cafe_inflows_by_prod[pid] += qty_canon
        # In services/inventory.py, 'return' adds +base to source_warehouse (internal return to warehouse),
        # so it is NOT subtracted at the cafe level; if department is set, subtract from section inflows.
        if vt == 'return' and dept_id is not None:
            section_inflows_by_sec_prod[(dept_id, pid)] -= qty_canon
        if vt == 'waste':
            recorded_waste_by_prod[pid] += qty_canon
            if dept_id is not None:
                recorded_waste_by_sec_prod[(dept_id, pid)] += qty_canon
        if vt == 'sale':
            direct_sales_by_prod[pid] += qty_canon
            if dept_id is not None:
                direct_sales_by_sec_prod[(dept_id, pid)] += qty_canon
        if vt in ('issue', 'direct_delivery') or (vt == 'transfer' and v.department_id is not None):
            if dept_id is not None:
                section_inflows_by_sec_prod[(dept_id, pid)] += qty_canon

        if vt != 'adjustment':
            voucher_details_by_prod[pid].append({
                'source_type': 'voucher',
                'voucher_id': v.id,
                'voucher_number': v.voucher_number,
                'voucher_type': vt,
                'voucher_type_label': _VOUCHER_TYPE_LABELS.get(vt, vt),
                'date': v.date.isoformat() if v.date else None,
                'date_jalali': _format_jalali_date(v.date) if v.date else None,
                'department_id': dept_id,
                'department_name': dept_obj.name if dept_obj else '—',
                'warehouse_name': wh_obj.name if wh_obj else '—',
                'qty': _q_qty(qty_canon),
                'raw_qty': _q_qty(raw_qty),
                'raw_unit': raw_u,
                'unit': prod_canonical_unit[pid],
                'cost': cost_val,
                'description': desc,
            })

    vi_by_voucher: dict[int, list[WarehouseVoucherItem]] = defaultdict(list)
    for vi in voucher_items:
        vi_by_voucher[vi.voucher_id].append(vi)

    for v in included_vouchers:
        v_items = vi_by_voucher.get(v.id, [])
        if v.id not in post_period_edited_vids:
            for vi in v_items:
                vi_si = vi.stock_item
                prod = vi.product or (vi_si.product if vi_si else None)
                if prod is None:
                    continue
                raw_u = _voucher_item_unit_name(vi, prod)
                qty_canon = convert_for_product(prod.id, vi.base_quantity, raw_u, f'حواله {v.voucher_number}')
                _record_voucher_movement(
                    v=v,
                    prod=prod,
                    si=vi_si,
                    qty_canon=qty_canon,
                    raw_qty=vi.base_quantity,
                    raw_u=raw_u,
                    desc=vi.description or v.description or '',
                )
        else:
            cur_qty_by_pid: dict[int, Decimal] = defaultdict(lambda: _ZERO)
            meta_by_pid: dict[int, dict] = {}
            for vi in v_items:
                vi_si = vi.stock_item
                prod = vi.product or (vi_si.product if vi_si else None)
                if prod is None:
                    continue
                pid = prod.id
                raw_u = _voucher_item_unit_name(vi, prod)
                q_c = convert_for_product(pid, vi.base_quantity, raw_u, f'حواله {v.voucher_number}')
                cur_qty_by_pid[pid] += q_c
                if pid not in meta_by_pid:
                    meta_by_pid[pid] = {
                        'prod': prod,
                        'si': vi_si,
                        'desc': vi.description or v.description or '',
                    }

            edit_adj_by_pid: dict[int, Decimal] = defaultdict(lambda: _ZERO)
            for tx in post_end_edit_txs_by_v.get(v.id, []):
                si = tx.stock_item
                prod = si.product if si else None
                if prod is None:
                    continue
                pid = prod.id
                if v.voucher_type == 'transfer':
                    wh_id = si.warehouse_id if si else None
                    if v.source_warehouse_id and wh_id != v.source_warehouse_id:
                        continue
                raw_u = _tx_unit_name(tx, prod)
                stock_delta = Decimal(str(tx.new_quantity or 0)) - Decimal(str(tx.previous_quantity or 0))
                delta_canon = convert_for_product(
                    pid, stock_delta, raw_u, f'اصلاح پس از دوره حواله {v.voucher_number}'
                )
                s = _voucher_move_sign(v.voucher_type, tx=tx, voucher=v)
                edit_adj_by_pid[pid] -= s * delta_canon
                if pid not in meta_by_pid:
                    meta_by_pid[pid] = {
                        'prod': prod,
                        'si': si,
                        'desc': v.description or '',
                    }

            for pid in sorted(set(cur_qty_by_pid.keys()) | set(edit_adj_by_pid.keys())):
                qty_canon = cur_qty_by_pid.get(pid, _ZERO) + edit_adj_by_pid.get(pid, _ZERO)
                if qty_canon <= _ZERO:
                    continue
                meta = meta_by_pid[pid]
                _record_voucher_movement(
                    v=v,
                    prod=meta['prod'],
                    si=meta['si'],
                    qty_canon=qty_canon,
                    raw_qty=qty_canon,
                    raw_u=prod_canonical_unit[pid],
                    desc=meta['desc'],
                )

    for tx in non_voucher_in_txs:
        si = tx.stock_item
        prod = si.product if si else None
        if prod is None:
            continue
        pid = prod.id
        active_products_set.add(pid)
        raw_u = _tx_unit_name(tx, prod)
        qty_canon = convert_for_product(pid, tx.quantity, raw_u, f'تراکنش ورود #{tx.id}')
        cafe_inflows_by_prod[pid] += qty_canon
        voucher_details_by_prod[pid].append({
            'source_type': 'stock_transaction_in',
            'voucher_id': None,
            'voucher_number': tx.reference_type or f'TX-{tx.id}',
            'voucher_type': 'in',
            'voucher_type_label': 'ورود انبار',
            'date': tx.created_at.isoformat() if tx.created_at else None,
            'date_jalali': _format_jalali_date(tx.created_at) if tx.created_at else None,
            'department_id': None,
            'department_name': '—',
            'warehouse_name': si.warehouse.name if (si and si.warehouse) else '—',
            'qty': _q_qty(qty_canon),
            'raw_qty': _q_qty(tx.quantity),
            'raw_unit': raw_u,
            'unit': prod_canonical_unit[pid],
            'cost': _q_cost(qty_canon * prod_unit_price[pid]),
            'description': tx.description or '',
        })

    for tx in pre_period_reopen_in_txs:
        si = tx.stock_item
        prod = si.product if si else None
        if prod is None:
            continue
        pid = prod.id
        active_products_set.add(pid)
        raw_u = _tx_unit_name(tx, prod)
        qty_canon = convert_for_product(pid, tx.quantity, raw_u, f'بازگشایی تخصیص انبار #{tx.id}')
        cafe_inflows_by_prod[pid] += qty_canon
        voucher_details_by_prod[pid].append({
            'source_type': 'stock_transaction_in',
            'voucher_id': None,
            'voucher_number': tx.reference_type or f'TX-{tx.id}',
            'voucher_type': 'in',
            'voucher_type_label': 'بازگشایی تخصیص انبار (دوره قبل)',
            'date': tx.created_at.isoformat() if tx.created_at else None,
            'date_jalali': _format_jalali_date(tx.created_at) if tx.created_at else None,
            'department_id': None,
            'department_name': '—',
            'warehouse_name': si.warehouse.name if (si and si.warehouse) else '—',
            'qty': _q_qty(qty_canon),
            'raw_qty': _q_qty(tx.quantity),
            'raw_unit': raw_u,
            'unit': prod_canonical_unit[pid],
            'cost': _q_cost(qty_canon * prod_unit_price[pid]),
            'description': tx.description or 'بازگشایی تخصیص انبار (دوره قبل)',
        })

    for tx in active_out_txs:
        si = tx.stock_item
        prod = si.product if si else None
        if prod is None:
            continue
        pid = prod.id
        active_products_set.add(pid)
        raw_u = _tx_unit_name(tx, prod)
        qty_canon = convert_for_product(pid, tx.quantity, raw_u, f'تراکنش خروج #{tx.id}')

        dept_id = None
        section_name = 'نامشخص'
        if tx.reference_type in ('officer_assignment', 'purchase_item') and tx.reference_id:
            pi = pi_map.get(tx.reference_id)
            if pi and pi.request:
                req_user = pi.request.user
                section_name = _item_section_name(req_user)
                dept_id = getattr(req_user, 'department_id', None)
        elif tx.reference_type == 'warehouse_request' and tx.reference_id:
            wr = wh_req_map.get(tx.reference_id)
            if wr:
                req_user = wr.user
                section_name = _item_section_name(req_user)
                dept_id = getattr(req_user, 'department_id', None)
        elif tx.reference_type == 'stock_request' and tx.reference_id:
            sr = sreq_map.get(tx.reference_id)
            if sr:
                req_user = (
                    sr.purchase_item.request.user
                    if (sr.purchase_item and sr.purchase_item.request)
                    else sr.requested_by
                )
                section_name = _item_section_name(req_user)
                dept_id = getattr(req_user, 'department_id', None)
        else:
            prod_depts = list(prod.departments.all())
            if len(prod_depts) == 1:
                section_name = prod_depts[0].name
                dept_id = prod_depts[0].id
            elif prod.usage_location and prod.usage_location not in ('general', 'multi'):
                section_name = _item_section_name(
                    type('U', (), {'role': prod.usage_location, 'department': None})()
                )
            elif tx.created_by:
                section_name = _item_section_name(tx.created_by)
                dept_id = getattr(tx.created_by, 'department_id', None)

        if not dept_id and section_name in dept_by_name:
            dept_id = dept_by_name[section_name]
        if dept_id not in dept_map:
            dept_id = None

        if dept_id is not None:
            section_inflows_by_sec_prod[(dept_id, pid)] += qty_canon

        dept_obj = dept_map.get(dept_id) if dept_id else None
        voucher_details_by_prod[pid].append({
            'source_type': 'stock_transaction_out',
            'voucher_id': None,
            'voucher_number': tx.reference_type or f'TX-{tx.id}',
            'voucher_type': 'out',
            'voucher_type_label': 'خروج انبار',
            'date': tx.created_at.isoformat() if tx.created_at else None,
            'date_jalali': _format_jalali_date(tx.created_at) if tx.created_at else None,
            'department_id': dept_id,
            'department_name': dept_obj.name if dept_obj else section_name,
            'warehouse_name': si.warehouse.name if (si and si.warehouse) else '—',
            'qty': _q_qty(qty_canon),
            'raw_qty': _q_qty(tx.quantity),
            'raw_unit': raw_u,
            'unit': prod_canonical_unit[pid],
            'cost': _q_cost(qty_canon * prod_unit_price[pid]),
            'description': tx.description or '',
        })

    # 10) Menu sales (COGS) attribution per department & unassigned_menu_sales
    menu_sales_by_prod: dict[int, Decimal] = defaultdict(lambda: _ZERO)
    menu_sales_by_sec_prod: dict[tuple[int, int], Decimal] = defaultdict(lambda: _ZERO)
    unassigned_agg: dict[tuple[int, int | None, str], Decimal] = defaultdict(lambda: _ZERO)
    unmapped_menu_sections: set[str] = set()

    for entry in dish_raw_entries:
        pid = entry['product_id']
        active_products_set.add(pid)
        qty_canon = convert_for_product(
            pid, entry['raw_qty'], entry['raw_unit'], f'فروش منو «{entry["dish_name"]}»'
        )
        menu_sales_by_prod[pid] += qty_canon
        dept_id = entry['department_id']
        if dept_id is not None:
            menu_sales_by_sec_prod[(dept_id, pid)] += qty_canon
        else:
            ms_id = entry['menu_section_id']
            ms_name = entry['menu_section_name']
            unassigned_agg[(pid, ms_id, ms_name)] += qty_canon
            unmapped_menu_sections.add(ms_name)

    for ms_name in sorted(unmapped_menu_sections):
        _add_warning(
            warnings,
            seen_warnings,
            f'بخش منوی «{ms_name}» به هیچ سکشنی متصل نیست؛ فروش منوی آن در بخش «فروش منوی بدون سکشن» قرار گرفت.',
        )

    unassigned_menu_sales: list[dict] = []
    unassigned_menu_sales_cost = _ZERO
    for (pid, ms_id, ms_name), qty_val in unassigned_agg.items():
        prod = product_map.get(pid)
        if prod is None:
            continue
        cost_val = _q_cost(qty_val * prod_unit_price[pid])
        unassigned_menu_sales_cost += cost_val
        unassigned_menu_sales.append({
            'product_id': pid,
            'product_name': prod.name,
            'menu_section_id': ms_id,
            'menu_section_name': ms_name,
            'qty': _q_qty(qty_val),
            'unit': prod_canonical_unit[pid],
            'cost': cost_val,
        })
    unassigned_menu_sales.sort(key=lambda r: (r['cost'], r['qty']), reverse=True)

    # 11) Prepare filter criteria
    allowed_cat_ids: AbstractSet[int | None] | None = None
    if category_id is not None and str(category_id).strip() != '':
        cat_str = str(category_id).strip()
        if cat_str == 'none':
            allowed_cat_ids = {None}
        elif cat_str.isdigit():
            cid_int = int(cat_str)
            child_ids = {c.id for c in categories if c.parent_id == cid_int}
            allowed_cat_ids = {cid_int} | child_ids

    search_q = (search or '').strip().lower()
    filter_section_id = int(section_id) if (section_id is not None and str(section_id).strip().isdigit()) else None

    def _product_matches_base_filters(pid: int) -> bool:
        prod = product_map.get(pid)
        if prod is None:
            return False
        cat_id, cat_name, _ = prod_cat_info[pid]
        if allowed_cat_ids is not None and cat_id not in allowed_cat_ids:
            return False
        if only_recipe_items and prod_is_non_recipe[pid]:
            return False
        if search_q:
            if search_q not in prod.name.lower() and search_q not in cat_name.lower():
                return False
        return True

    # 12) Section-level breakdown & per-product non-recipe-dept usage aggregation
    sec_opening_by_prod: dict[int, Decimal] = defaultdict(lambda: _ZERO)
    sec_closing_by_prod: dict[int, Decimal] = defaultdict(lambda: _ZERO)
    staff_other_usage_by_prod: dict[int, Decimal] = defaultdict(lambda: _ZERO)
    sec_breakdown_by_prod: dict[int, list[dict]] = defaultdict(list)

    sections_report_all: list[dict] = []
    # Keep track of products present in each department (for section_id filter on cafe_items)
    dept_product_ids: dict[int, set[int]] = defaultdict(set)

    for dept in departments:
        did = dept.id
        is_recipe_dept = bool(dept.is_recipe_department)

        # Collect all product_ids having any section count, inflow, or menu sale in this dept
        d_pids: set[int] = set()
        for (d_id, _ph, p_id) in section_raw_counts:
            if d_id == did:
                d_pids.add(p_id)
        for (d_id, _ph, p_id) in section_prep_counts:
            if d_id == did:
                d_pids.add(p_id)
        for (d_id, p_id) in section_inflows_by_sec_prod:
            if d_id == did:
                d_pids.add(p_id)
        for (d_id, p_id) in menu_sales_by_sec_prod:
            if d_id == did:
                d_pids.add(p_id)
        for (d_id, p_id) in recorded_waste_by_sec_prod:
            if d_id == did:
                d_pids.add(p_id)
        for (d_id, p_id) in direct_sales_by_sec_prod:
            if d_id == did:
                d_pids.add(p_id)

        sec_items_filtered: list[dict] = []
        summary_acc = {
            'opening_cost': _ZERO,
            'inflows_cost': _ZERO,
            'closing_cost': _ZERO,
            'actual_usage_cost': _ZERO,
            'menu_sales_cost': _ZERO,
            'recorded_waste_cost': _ZERO,
            'direct_sales_cost': _ZERO,
            'other_usage_cost': _ZERO,
            'accounted_usage_cost': _ZERO,
            'variance_cost': _ZERO,
        }

        for pid in sorted(d_pids, key=lambda p: product_map[p].name if p in product_map else ''):
            prod = product_map.get(pid)
            if prod is None:
                continue

            raw_open = section_raw_counts.get((did, PeriodInventoryCount.PHASE_OPENING, pid), _ZERO)
            prep_open = section_prep_counts.get((did, PeriodInventoryCount.PHASE_OPENING, pid), _ZERO)
            open_qty = raw_open + prep_open

            raw_close = section_raw_counts.get((did, PeriodInventoryCount.PHASE_CLOSING, pid), _ZERO)
            prep_close = section_prep_counts.get((did, PeriodInventoryCount.PHASE_CLOSING, pid), _ZERO)
            close_qty = raw_close + prep_close

            inflows_qty = section_inflows_by_sec_prod.get((did, pid), _ZERO)
            menu_qty = menu_sales_by_sec_prod.get((did, pid), _ZERO)
            sec_waste_qty = recorded_waste_by_sec_prod.get((did, pid), _ZERO)
            sec_sale_qty = direct_sales_by_sec_prod.get((did, pid), _ZERO)
            actual_sec_usage = open_qty + inflows_qty - close_qty

            # Accumulate global section opening/closing regardless of filters
            sec_opening_by_prod[pid] += open_qty
            sec_closing_by_prod[pid] += close_qty

            is_non_recipe = prod_is_non_recipe[pid]
            if not is_recipe_dept:
                other_qty = actual_sec_usage - menu_qty
                accounted_qty = actual_sec_usage
                sec_var_qty = _ZERO
                staff_other_usage_by_prod[pid] += other_qty
            elif is_non_recipe:
                other_qty = actual_sec_usage - menu_qty
                accounted_qty = actual_sec_usage
                sec_var_qty = _ZERO
            else:
                other_qty = _ZERO
                accounted_qty = menu_qty
                sec_var_qty = actual_sec_usage - accounted_qty

            u_price = prod_unit_price[pid]
            canon_u = prod_canonical_unit[pid]
            cat_id, cat_name, _ = prod_cat_info[pid]

            open_cost = _q_cost(open_qty * u_price)
            raw_open_cost = _q_cost(raw_open * u_price)
            prep_open_cost = _q_cost(prep_open * u_price)
            inflows_cost = _q_cost(inflows_qty * u_price)
            close_cost = _q_cost(close_qty * u_price)
            raw_close_cost = _q_cost(raw_close * u_price)
            prep_close_cost = _q_cost(prep_close * u_price)
            actual_sec_cost = _q_cost(actual_sec_usage * u_price)
            menu_cost = _q_cost(menu_qty * u_price)
            sec_waste_cost = _q_cost(sec_waste_qty * u_price)
            sec_sale_cost = _q_cost(sec_sale_qty * u_price)
            other_cost = _q_cost(other_qty * u_price)
            accounted_cost = _q_cost(accounted_qty * u_price)
            sec_var_cost = _q_cost(sec_var_qty * u_price)

            sec_breakdown_by_prod[pid].append({
                'department_id': did,
                'department_name': dept.name,
                'is_recipe_department': is_recipe_dept,
                'opening_qty': _q_qty(open_qty),
                'inflows_qty': _q_qty(inflows_qty),
                'closing_qty': _q_qty(close_qty),
                'actual_section_usage_qty': _q_qty(actual_sec_usage),
                'menu_sales_qty': _q_qty(menu_qty),
                'recorded_waste_qty': _q_qty(sec_waste_qty),
                'direct_sales_qty': _q_qty(sec_sale_qty),
                'other_usage_qty': _q_qty(other_qty),
                'section_variance_qty': _q_qty(sec_var_qty),
                'actual_section_usage_cost': actual_sec_cost,
                'menu_sales_cost': menu_cost,
                'recorded_waste_cost': sec_waste_cost,
                'direct_sales_cost': sec_sale_cost,
                'other_usage_cost': other_cost,
                'section_variance_cost': sec_var_cost,
            })

            if not _product_matches_base_filters(pid):
                continue

            dept_product_ids[did].add(pid)
            summary_acc['opening_cost'] += open_cost
            summary_acc['inflows_cost'] += inflows_cost
            summary_acc['closing_cost'] += close_cost
            summary_acc['actual_usage_cost'] += actual_sec_cost
            summary_acc['menu_sales_cost'] += menu_cost
            summary_acc['recorded_waste_cost'] += sec_waste_cost
            summary_acc['direct_sales_cost'] += sec_sale_cost
            summary_acc['other_usage_cost'] += other_cost
            summary_acc['accounted_usage_cost'] += accounted_cost
            summary_acc['variance_cost'] += sec_var_cost

            sec_items_filtered.append({
                'product_id': pid,
                'product_name': prod.name,
                'category_id': cat_id,
                'category_name': cat_name,
                'unit': canon_u,
                'unit_price': u_price,
                'has_price': prod_has_price[pid],
                'is_non_recipe': is_non_recipe,
                'unit_mismatch': bool(prod_mismatches.get(pid)),
                'mismatch_warnings': list(prod_mismatches.get(pid, [])),
                'opening_qty': _q_qty(open_qty),
                'raw_opening_qty': _q_qty(raw_open),
                'prep_opening_qty': _q_qty(prep_open),
                'inflows_qty': _q_qty(inflows_qty),
                'closing_qty': _q_qty(close_qty),
                'raw_closing_qty': _q_qty(raw_close),
                'prep_closing_qty': _q_qty(prep_close),
                'actual_section_usage_qty': _q_qty(actual_sec_usage),
                'menu_sales_qty': _q_qty(menu_qty),
                'recorded_waste_qty': _q_qty(sec_waste_qty),
                'direct_sales_qty': _q_qty(sec_sale_qty),
                'other_usage_qty': _q_qty(other_qty),
                'accounted_usage_qty': _q_qty(accounted_qty),
                'section_variance_qty': _q_qty(sec_var_qty),
                'opening_cost': open_cost,
                'raw_opening_cost': raw_open_cost,
                'prep_opening_cost': prep_open_cost,
                'inflows_cost': inflows_cost,
                'closing_cost': close_cost,
                'raw_closing_cost': raw_close_cost,
                'prep_closing_cost': prep_close_cost,
                'actual_section_usage_cost': actual_sec_cost,
                'menu_sales_cost': menu_cost,
                'recorded_waste_cost': sec_waste_cost,
                'direct_sales_cost': sec_sale_cost,
                'other_usage_cost': other_cost,
                'accounted_usage_cost': accounted_cost,
                'section_variance_cost': sec_var_cost,
                'prep_sources': list(prep_sources_by_sec_prod.get((did, pid), [])),
            })

        # Include active departments or inactive departments with activity
        if dept.is_active or d_pids:
            sections_report_all.append({
                'department_id': did,
                'department_name': dept.name,
                'is_recipe_department': is_recipe_dept,
                'summary': {k: _q_cost(v) for k, v in summary_acc.items()},
                'items': sec_items_filtered,
            })

    # 13) Build cafe_items (unfiltered first for grand totals, then apply filters)
    all_cafe_items: list[dict] = []
    for pid in active_products_set:
        prod = product_map.get(pid)
        if prod is None:
            continue

        wh_open = wh_opening_by_prod.get(pid, _ZERO)
        sec_open = sec_opening_by_prod.get(pid, _ZERO)
        open_qty = wh_open + sec_open

        inflows_qty = cafe_inflows_by_prod.get(pid, _ZERO)
        returns_qty = supplier_returns_by_prod.get(pid, _ZERO)

        wh_close = wh_eff_closing_by_prod.get(pid, _ZERO)
        sec_close = sec_closing_by_prod.get(pid, _ZERO)
        close_qty = wh_close + sec_close

        wh_sys_close = wh_sys_closing_by_prod.get(pid, _ZERO)
        wh_phys_close = wh_phys_closing_by_prod.get(pid)
        wh_var_qty = wh_variance_by_prod.get(pid, _ZERO)

        actual_usage_qty = open_qty + inflows_qty - returns_qty - close_qty
        menu_qty = menu_sales_by_prod.get(pid, _ZERO)
        waste_qty = recorded_waste_by_prod.get(pid, _ZERO)
        sale_qty = direct_sales_by_prod.get(pid, _ZERO)

        is_non_recipe = prod_is_non_recipe[pid]
        staff_other_qty = staff_other_usage_by_prod.get(pid, _ZERO)

        # warehouse shortage = -wh_var_qty (positive when physical < system)
        if is_non_recipe:
            other_qty = actual_usage_qty + wh_var_qty - menu_qty - waste_qty - sale_qty
            accounted_qty = menu_qty + waste_qty + sale_qty + other_qty
            unexplained_qty = _ZERO
        else:
            other_qty = staff_other_qty
            accounted_qty = menu_qty + waste_qty + sale_qty + other_qty
            unexplained_qty = actual_usage_qty - accounted_qty + wh_var_qty

        has_any_activity = (
            any(
                v != _ZERO
                for v in (
                    open_qty,
                    inflows_qty,
                    returns_qty,
                    close_qty,
                    wh_sys_close,
                    actual_usage_qty,
                    menu_qty,
                    waste_qty,
                    sale_qty,
                    other_qty,
                    unexplained_qty,
                    wh_var_qty,
                )
            )
            or wh_phys_close is not None
            or bool(prod_mismatches.get(pid))
            or bool(prep_sources_by_prod.get(pid))
        )
        if not has_any_activity:
            continue

        u_price = prod_unit_price[pid]
        canon_u = prod_canonical_unit[pid]
        cat_id, cat_name, _ = prod_cat_info[pid]

        row = {
            'product_id': pid,
            'product_name': prod.name,
            'category_id': cat_id,
            'category_name': cat_name,
            'unit': canon_u,
            'unit_price': u_price,
            'has_price': prod_has_price[pid],
            'is_non_recipe': is_non_recipe,
            'unit_mismatch': bool(prod_mismatches.get(pid)),
            'mismatch_warnings': list(prod_mismatches.get(pid, [])),
            'warehouse_opening_qty': _q_qty(wh_open),
            'section_opening_qty': _q_qty(sec_open),
            'opening_qty': _q_qty(open_qty),
            'cafe_inflows_qty': _q_qty(inflows_qty),
            'supplier_returns_qty': _q_qty(returns_qty),
            'warehouse_closing_qty': _q_qty(wh_close),
            'section_closing_qty': _q_qty(sec_close),
            'closing_qty': _q_qty(close_qty),
            'actual_usage_qty': _q_qty(actual_usage_qty),
            'menu_sales_qty': _q_qty(menu_qty),
            'recorded_waste_qty': _q_qty(waste_qty),
            'direct_sales_qty': _q_qty(sale_qty),
            'other_usage_qty': _q_qty(other_qty),
            'accounted_usage_qty': _q_qty(accounted_qty),
            'unexplained_variance_qty': _q_qty(unexplained_qty),
            'warehouse_variance_qty': _q_qty(wh_var_qty),
            'warehouse_system_closing_qty': _q_qty(wh_sys_close),
            'warehouse_physical_closing_qty': _q_qty(wh_phys_close) if wh_phys_close is not None else None,
            'warehouse_opening_cost': _q_cost(wh_open * u_price),
            'section_opening_cost': _q_cost(sec_open * u_price),
            'opening_cost': _q_cost(open_qty * u_price),
            'cafe_inflows_cost': _q_cost(inflows_qty * u_price),
            'supplier_returns_cost': _q_cost(returns_qty * u_price),
            'warehouse_closing_cost': _q_cost(wh_close * u_price),
            'section_closing_cost': _q_cost(sec_close * u_price),
            'closing_cost': _q_cost(close_qty * u_price),
            'actual_usage_cost': _q_cost(actual_usage_qty * u_price),
            'menu_sales_cost': _q_cost(menu_qty * u_price),
            'recorded_waste_cost': _q_cost(waste_qty * u_price),
            'direct_sales_cost': _q_cost(sale_qty * u_price),
            'other_usage_cost': _q_cost(other_qty * u_price),
            'accounted_usage_cost': _q_cost(accounted_qty * u_price),
            'unexplained_variance_cost': _q_cost(unexplained_qty * u_price),
            'warehouse_variance_cost': _q_cost(wh_var_qty * u_price),
            'warehouse_system_closing_cost': _q_cost(wh_sys_close * u_price),
            'warehouse_physical_closing_cost': (
                _q_cost(wh_phys_close * u_price) if wh_phys_close is not None else None
            ),
            'prep_sources': list(prep_sources_by_prod.get(pid, [])),
            'section_breakdown': list(sec_breakdown_by_prod.get(pid, [])),
            'voucher_details': list(voucher_details_by_prod.get(pid, [])),
        }
        all_cafe_items.append(row)

    all_cafe_items.sort(
        key=lambda r: (
            abs(r['unexplained_variance_cost']),
            r['actual_usage_cost'],
            r['product_name'],
        ),
        reverse=True,
    )

    total_actual_usage_cost_all = _q_cost(
        sum((r['actual_usage_cost'] for r in all_cafe_items), _ZERO)
    )

    # Apply filters to cafe_items & sections
    if filter_section_id is not None:
        sections_report = [
            s for s in sections_report_all if s['department_id'] == filter_section_id
        ]
        allowed_sec_pids = dept_product_ids.get(filter_section_id, set())
        filtered_cafe_items = [
            r
            for r in all_cafe_items
            if _product_matches_base_filters(r['product_id']) and r['product_id'] in allowed_sec_pids
        ]
    else:
        sections_report = sections_report_all
        filtered_cafe_items = [
            r for r in all_cafe_items if _product_matches_base_filters(r['product_id'])
        ]

    # 14) KPI aggregation
    if filter_section_id is not None:
        kpi_actual_usage_cost = _q_cost(
            sum((s['summary']['actual_usage_cost'] for s in sections_report), _ZERO)
        )
        kpi_menu_sales_cost = _q_cost(
            sum((s['summary']['menu_sales_cost'] for s in sections_report), _ZERO)
        )
        kpi_recorded_waste_cost = _q_cost(
            sum((s['summary']['recorded_waste_cost'] for s in sections_report), _ZERO)
        )
        kpi_direct_sales_cost = _q_cost(
            sum((s['summary']['direct_sales_cost'] for s in sections_report), _ZERO)
        )
        kpi_other_usage_cost = _q_cost(
            sum((s['summary']['other_usage_cost'] for s in sections_report), _ZERO)
        )
        kpi_staff_usage_cost = _q_cost(
            sum(
                (s['summary']['other_usage_cost'] for s in sections_report if not s['is_recipe_department']),
                _ZERO,
            )
        )
        kpi_non_recipe_usage_cost = _q_cost(
            sum(
                (
                    it['other_usage_cost']
                    for s in sections_report
                    for it in s['items']
                    if it['is_non_recipe']
                ),
                _ZERO,
            )
        )
        kpi_unexplained_variance_cost = _q_cost(
            sum((s['summary']['variance_cost'] for s in sections_report), _ZERO)
        )
        kpi_warehouse_variance_cost = _q_cost(
            sum((r['warehouse_variance_cost'] for r in filtered_cafe_items), _ZERO)
        )
    else:
        kpi_actual_usage_cost = _q_cost(
            sum((r['actual_usage_cost'] for r in filtered_cafe_items), _ZERO)
        )
        kpi_menu_sales_cost = _q_cost(
            sum((r['menu_sales_cost'] for r in filtered_cafe_items), _ZERO)
        )
        kpi_recorded_waste_cost = _q_cost(
            sum((r['recorded_waste_cost'] for r in filtered_cafe_items), _ZERO)
        )
        kpi_direct_sales_cost = _q_cost(
            sum((r['direct_sales_cost'] for r in filtered_cafe_items), _ZERO)
        )
        kpi_other_usage_cost = _q_cost(
            sum((r['other_usage_cost'] for r in filtered_cafe_items), _ZERO)
        )
        kpi_staff_usage_cost = _q_cost(
            sum(
                (s['summary']['other_usage_cost'] for s in sections_report if not s['is_recipe_department']),
                _ZERO,
            )
        )
        kpi_non_recipe_usage_cost = _q_cost(
            sum(
                (r['other_usage_cost'] for r in filtered_cafe_items if r['is_non_recipe']),
                _ZERO,
            )
        )
        kpi_unexplained_variance_cost = _q_cost(
            sum((r['unexplained_variance_cost'] for r in filtered_cafe_items), _ZERO)
        )
        kpi_warehouse_variance_cost = _q_cost(
            sum((r['warehouse_variance_cost'] for r in filtered_cafe_items), _ZERO)
        )

    if kpi_actual_usage_cost > _ZERO:
        unexplained_variance_pct = (
            (kpi_unexplained_variance_cost / kpi_actual_usage_cost) * Decimal('100')
        ).quantize(_COST_Q, rounding=ROUND_HALF_UP)
    else:
        unexplained_variance_pct = _ZERO

    kpis = {
        'actual_usage_cost': kpi_actual_usage_cost,
        'total_actual_usage_cost': total_actual_usage_cost_all,
        'menu_sales_cost': kpi_menu_sales_cost,
        'recorded_waste_cost': kpi_recorded_waste_cost,
        'other_usage_cost': kpi_other_usage_cost,
        'staff_usage_cost': kpi_staff_usage_cost,
        'direct_sales_cost': kpi_direct_sales_cost,
        'non_recipe_usage_cost': kpi_non_recipe_usage_cost,
        'unexplained_variance_cost': kpi_unexplained_variance_cost,
        'unexplained_variance_pct': unexplained_variance_pct,
        'warehouse_variance_cost': kpi_warehouse_variance_cost,
        'warehouse_audit_mode': 'physical' if any_physical_warehouse_mode else 'system',
        'unassigned_menu_sales_cost': _q_cost(unassigned_menu_sales_cost),
        'items_count': len(filtered_cafe_items),
        'mismatch_count': sum(1 for r in filtered_cafe_items if r['unit_mismatch']),
    }

    return {
        'period': {
            'id': period.id,
            'title': period.title,
            'period_start': period.period_start.isoformat() if period.period_start else None,
            'period_end': period.period_end.isoformat() if period.period_end else None,
            'status': period.status,
            'cogs_report_id': period.cogs_report_id,
            'previous_period_id': period.previous_period_id,
        },
        'kpis': kpis,
        'cafe_items': filtered_cafe_items,
        'sections': sections_report,
        'warehouses': warehouses_report,
        'unassigned_menu_sales': unassigned_menu_sales,
        'warnings': warnings,
    }
