"""Warehouse voucher diagnostic and write-proposal MCP tools."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from mcp_bridge.auth import McpAuthContext
from mcp_bridge.policy import resolve_cafe_for_operation
from mcp_bridge.protocol import McpToolSpec, register_tool
from mcp_bridge.safety import (
    compute_canonical_hash,
    create_pending_change,
    register_proposal_handler,
)
from purchases.models import (
    Cafe,
    Department,
    Product,
    StockItem,
    Unit,
    Warehouse,
    WarehouseVoucher,
    WarehouseVoucherItem,
)
from purchases.services.inventory import (
    ALLOW_NEGATIVE_STOCK,
    edit_finalized_voucher,
    reverse_voucher,
)
from purchases.services.units import units_are_compatible

_READ_ONLY_ANNOTATIONS = {'readOnlyHint': True, 'destructiveHint': False}
_WRITE_PROPOSAL_ANNOTATIONS = {'readOnlyHint': False, 'destructiveHint': False}

VALID_VOUCHER_FIX_ACTIONS = ('edit_finalized', 'reverse', 'edit_draft')

ALL_VOUCHER_CHECKS = (
    'tx_mismatch',
    'invalid_values',
    'stale_pending',
    'possible_duplicates',
)
_ALL_CHECKS_SET = frozenset(ALL_VOUCHER_CHECKS)


def _parse_int_arg(value: Any, name: str, default: int | None = None) -> int | None:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError(f'Invalid integer value for {name}.')
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f'Invalid integer value for {name}.') from exc


def _parse_date_bound(raw: Any, name: str, *, end_of_day: bool = False) -> datetime | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f'{name} must be an ISO date or datetime string.')
    text = raw.strip()
    dt = parse_datetime(text)
    if dt is not None:
        if timezone.is_naive(dt):
            dt = timezone.make_aware(dt, timezone.get_current_timezone())
        return dt
    d = parse_date(text)
    if d is not None:
        t = time.max if end_of_day else time.min
        return timezone.make_aware(datetime.combine(d, t), timezone.get_current_timezone())
    raise ValueError(f'Invalid ISO date/datetime for {name}: {raw}')


def _resolve_item_product(item: WarehouseVoucherItem):
    if item.product_id and item.product is not None:
        return item.product
    if item.stock_item_id and item.stock_item is not None:
        return item.stock_item.product
    return None


def _serialize_voucher_items(items: list[WarehouseVoucherItem]) -> list[dict[str, Any]]:
    serialized: list[dict[str, Any]] = []
    for item in items:
        product = _resolve_item_product(item)
        serialized.append({
            'id': item.id,
            'product_id': product.id if product is not None else None,
            'product_name': product.name if product is not None else None,
            'unit': item.unit.name if item.unit is not None else None,
            'base_quantity': str(item.base_quantity),
            'unit_price': str(item.unit_price),
        })
    return serialized


def _make_finding(
    voucher: WarehouseVoucher,
    items: list[WarehouseVoucherItem],
    issue_code: str,
    detail: str,
) -> dict[str, Any]:
    return {
        'voucher_id': voucher.id,
        'voucher_number': voucher.voucher_number,
        'voucher_type': voucher.voucher_type,
        'status': voucher.status,
        'issue_code': issue_code,
        'detail': detail,
        'created_at': voucher.created_at.isoformat() if voucher.created_at else None,
        'items': _serialize_voucher_items(items),
    }


def _diagnose_vouchers_handler(
    ctx: McpAuthContext,
    arguments: dict[str, Any],
    base_url: str,
) -> dict[str, Any]:
    cafe_code = arguments.get('cafe_code')
    cafe = resolve_cafe_for_operation(str(cafe_code or ''), ctx.is_global, ctx.allowed_cafe_ids)

    raw_checks = arguments.get('checks')
    if raw_checks is None:
        active_checks = set(ALL_VOUCHER_CHECKS)
    else:
        if not isinstance(raw_checks, list) or not all(isinstance(c, str) for c in raw_checks):
            raise ValueError('checks must be a list of check names.')
        unknown = [c for c in raw_checks if c not in _ALL_CHECKS_SET]
        if unknown:
            raise ValueError(f'Unknown diagnostic checks: {", ".join(unknown)}')
        active_checks = set(raw_checks)

    stale_days = _parse_int_arg(arguments.get('stale_days'), 'stale_days', 7)
    assert stale_days is not None
    if stale_days < 0:
        raise ValueError('stale_days must be >= 0.')

    max_rows = max(1, int(getattr(settings, 'MCP_SQL_MAX_ROWS', 200)))
    limit = _parse_int_arg(arguments.get('limit'), 'limit', 50)
    assert limit is not None
    limit = max(1, min(limit, max_rows))

    date_from = _parse_date_bound(arguments.get('date_from'), 'date_from', end_of_day=False)
    date_to = _parse_date_bound(arguments.get('date_to'), 'date_to', end_of_day=True)
    warehouse_id = _parse_int_arg(arguments.get('warehouse_id'), 'warehouse_id')
    product_id = _parse_int_arg(arguments.get('product_id'), 'product_id')
    search = arguments.get('search')

    qs = (
        WarehouseVoucher.objects.filter(cafe=cafe)
        .select_related('source_warehouse', 'destination_warehouse', 'department')
        .prefetch_related(
            'items__product__unit',
            'items__stock_item__product__unit',
            'items__unit',
            'stock_transactions__stock_item',
        )
        .order_by('-created_at', '-id')
    )

    if date_from is not None:
        qs = qs.filter(date__gte=date_from)
    if date_to is not None:
        qs = qs.filter(date__lte=date_to)
    if warehouse_id is not None:
        qs = qs.filter(Q(source_warehouse_id=warehouse_id) | Q(destination_warehouse_id=warehouse_id))
    if product_id is not None:
        qs = qs.filter(
            Q(items__product_id=product_id) | Q(items__stock_item__product_id=product_id)
        ).distinct()
    if search is not None:
        if not isinstance(search, str):
            raise ValueError('search must be a string.')
        term = search.strip()
        if term:
            qs = qs.filter(Q(voucher_number__icontains=term) | Q(description__icontains=term))

    vouchers = list(qs)
    items_by_voucher: dict[int, list[WarehouseVoucherItem]] = {
        v.id: list(v.items.all()) for v in vouchers
    }

    findings: list[dict[str, Any]] = []
    stale_cutoff = timezone.now() - timedelta(days=stale_days)

    for v in vouchers:
        items = items_by_voucher[v.id]

        if 'tx_mismatch' in active_checks:
            if v.status == 'finalized' and v.reversed_at is None and len(items) > 0:
                txs = list(v.stock_transactions.all())
                if len(txs) == 0:
                    findings.append(
                        _make_finding(
                            v,
                            items,
                            'tx_mismatch',
                            f'Finalized voucher {v.voucher_number} has {len(items)} item(s) but 0 stock transactions.',
                        )
                    )
                else:
                    tx_product_ids = {
                        tx.stock_item.product_id
                        for tx in txs
                        if tx.stock_item_id and tx.stock_item is not None
                    }
                    missing_products: list[str] = []
                    for item in items:
                        prod = _resolve_item_product(item)
                        if prod is not None and prod.id not in tx_product_ids:
                            missing_products.append(f'{prod.name} (#{prod.id})')
                    if missing_products:
                        findings.append(
                            _make_finding(
                                v,
                                items,
                                'tx_mismatch',
                                f'Finalized voucher {v.voucher_number} is missing stock transactions for: '
                                + ', '.join(missing_products),
                            )
                        )

        if 'invalid_values' in active_checks:
            if (
                v.voucher_type == 'transfer'
                and v.source_warehouse_id is not None
                and v.source_warehouse_id == v.destination_warehouse_id
            ):
                findings.append(
                    _make_finding(
                        v,
                        items,
                        'same_source_destination',
                        f'Transfer voucher {v.voucher_number} has identical source and destination warehouse (#{v.source_warehouse_id}).',
                    )
                )

            for item in items:
                prod = _resolve_item_product(item)
                if item.base_quantity is None or item.base_quantity <= 0:
                    prod_label = prod.name if prod is not None else f'item #{item.id}'
                    findings.append(
                        _make_finding(
                            v,
                            items,
                            'non_positive_quantity',
                            f'Voucher {v.voucher_number} item {prod_label} has non-positive base_quantity ({item.base_quantity}).',
                        )
                    )
                if item.unit is not None and prod is not None and prod.unit is not None:
                    if not units_are_compatible(item.unit, prod.unit):
                        findings.append(
                            _make_finding(
                                v,
                                items,
                                'incompatible_unit',
                                f'Voucher {v.voucher_number} item {prod.name} uses unit "{item.unit.name}" '
                                f'which is incompatible with product unit "{prod.unit.name}".',
                            )
                        )

        if 'stale_pending' in active_checks:
            if v.status in ('draft', 'submitted') and v.created_at < stale_cutoff:
                findings.append(
                    _make_finding(
                        v,
                        items,
                        'stale_pending',
                        f'Voucher {v.voucher_number} has been in "{v.status}" status since {v.created_at.isoformat()} '
                        f'(older than {stale_days} days).',
                    )
                )

    if 'possible_duplicates' in active_checks:
        groups: dict[tuple[str, int | None, int | None], list[WarehouseVoucher]] = defaultdict(list)
        for v in vouchers:
            if v.reversed_at is None and v.status != 'reversed':
                key = (v.voucher_type, v.source_warehouse_id, v.destination_warehouse_id)
                groups[key].append(v)

        for group_vouchers in groups.values():
            if len(group_vouchers) < 2:
                continue
            ordered = sorted(group_vouchers, key=lambda x: (x.created_at, x.id))
            item_sigs: dict[int, set[tuple[int, Any]]] = {}
            for v in ordered:
                sigs: set[tuple[int, Any]] = set()
                for item in items_by_voucher[v.id]:
                    prod = _resolve_item_product(item)
                    if prod is not None:
                        sigs.add((prod.id, item.base_quantity))
                item_sigs[v.id] = sigs

            for i in range(len(ordered)):
                v_later = ordered[i]
                later_sigs = item_sigs[v_later.id]
                if not later_sigs:
                    continue
                matched_earlier: list[str] = []
                for j in range(i):
                    v_earlier = ordered[j]
                    if (v_later.created_at - v_earlier.created_at).total_seconds() <= 86400:
                        if later_sigs & item_sigs[v_earlier.id]:
                            matched_earlier.append(f'{v_earlier.voucher_number} (#{v_earlier.id})')
                if matched_earlier:
                    findings.append(
                        _make_finding(
                            v_later,
                            items_by_voucher[v_later.id],
                            'possible_duplicate',
                            f'Voucher {v_later.voucher_number} matches earlier voucher(s) within 24h on type, warehouses, '
                            f'product, and quantity: {", ".join(matched_earlier)}.',
                        )
                    )

    return {
        'cafe_code': cafe.code,
        'total_findings': len(findings),
        'findings': findings[:limit],
    }


def _parse_decimal_arg(value: Any, name: str, *, allow_zero: bool = False, allow_negative: bool = False) -> Decimal:
    if value is None or isinstance(value, bool):
        raise ValueError(f'Invalid decimal value for {name}.')
    try:
        dec = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f'Invalid decimal value for {name}.') from exc
    if not dec.is_finite():
        raise ValueError(f'Invalid decimal value for {name}.')
    if not allow_negative and dec < 0:
        raise ValueError(f'{name} must be non-negative.')
    if not allow_zero and dec == 0:
        raise ValueError(f'{name} must be greater than zero.')
    return dec


def _compute_voucher_movement_deltas(
    voucher_type: str,
    source_warehouse_id: int | None,
    destination_warehouse_id: int | None,
    lines: list[tuple[int, Decimal]],
) -> dict[tuple[int, int], Decimal]:
    """Compute net (product_id, warehouse_id) -> delta without mutating DB."""
    deltas: dict[tuple[int, int], Decimal] = defaultdict(lambda: Decimal('0'))
    for product_id, qty in lines:
        if voucher_type == 'receipt':
            if destination_warehouse_id is not None:
                deltas[(product_id, destination_warehouse_id)] += qty
        elif voucher_type in ('issue', 'sale', 'waste'):
            if source_warehouse_id is not None:
                deltas[(product_id, source_warehouse_id)] -= qty
        elif voucher_type == 'return':
            if source_warehouse_id is not None:
                deltas[(product_id, source_warehouse_id)] += qty
        elif voucher_type == 'transfer':
            if source_warehouse_id is not None:
                deltas[(product_id, source_warehouse_id)] -= qty
            if destination_warehouse_id is not None:
                deltas[(product_id, destination_warehouse_id)] += qty
        elif voucher_type == 'adjustment':
            if source_warehouse_id is not None:
                deltas[(product_id, source_warehouse_id)] += qty
        elif voucher_type == 'direct_delivery':
            # Net zero (+qty then -qty on destination_warehouse)
            pass
    return {k: v for k, v in deltas.items() if v != 0}


def _voucher_state_hash(payload: dict[str, Any], cafe: Cafe | None) -> str:
    """Hash current voucher header, ordered items, and involved StockItem quantities."""
    voucher_id = payload.get('voucher_id')
    qs = (
        WarehouseVoucher.objects.filter(pk=voucher_id)
        .prefetch_related('items__stock_item')
    )
    if cafe is not None:
        qs = qs.filter(cafe=cafe)
    voucher = qs.first()
    if voucher is None:
        return compute_canonical_hash({'missing_voucher_id': voucher_id})

    items = list(voucher.items.all().order_by('id'))
    serialized_items = [
        {
            'product_id': item.product_id,
            'stock_item_id': item.stock_item_id,
            'unit_id': item.unit_id,
            'base_quantity': str(item.base_quantity),
            'unit_price': str(item.unit_price),
            'description': item.description,
        }
        for item in items
    ]

    warehouse_ids: set[int] = set()
    if voucher.source_warehouse_id is not None:
        warehouse_ids.add(voucher.source_warehouse_id)
    if voucher.destination_warehouse_id is not None:
        warehouse_ids.add(voucher.destination_warehouse_id)

    product_ids: set[int] = set()
    for item in items:
        pid = item.product_id or (item.stock_item.product_id if item.stock_item_id and item.stock_item else None)
        if pid is not None:
            product_ids.add(pid)

    edits = payload.get('edits') or {}
    if isinstance(edits, dict):
        for wh_key in ('source_warehouse_id', 'destination_warehouse_id'):
            wh_val = edits.get(wh_key)
            if isinstance(wh_val, int):
                warehouse_ids.add(wh_val)
        for line in edits.get('lines') or []:
            if isinstance(line, dict) and isinstance(line.get('product_id'), int):
                product_ids.add(line['product_id'])

    stock_snapshot: list[tuple[int, int, str]] = []
    if warehouse_ids and product_ids:
        stock_snapshot = [
            (pid, wid, str(qty))
            for pid, wid, qty in StockItem.objects.filter(
                product_id__in=product_ids,
                warehouse_id__in=warehouse_ids,
            )
            .order_by('product_id', 'warehouse_id')
            .values_list('product_id', 'warehouse_id', 'quantity')
        ]

    state = {
        'voucher_id': voucher.id,
        'status': voucher.status,
        'reversed_at': voucher.reversed_at.isoformat() if voucher.reversed_at else None,
        'source_warehouse_id': voucher.source_warehouse_id,
        'destination_warehouse_id': voucher.destination_warehouse_id,
        'department_id': voucher.department_id,
        'date': voucher.date.isoformat() if voucher.date else None,
        'description': voucher.description,
        'items': serialized_items,
        'stock': stock_snapshot,
    }
    return compute_canonical_hash(state)


def _resolve_edit_objects(cafe: Cafe, edits: dict[str, Any]):
    source_wh = None
    if edits.get('source_warehouse_id') is not None:
        source_wh = Warehouse.objects.get(pk=edits['source_warehouse_id'], cafe=cafe)
    dest_wh = None
    if edits.get('destination_warehouse_id') is not None:
        dest_wh = Warehouse.objects.get(pk=edits['destination_warehouse_id'], cafe=cafe)
    dept = None
    if edits.get('department_id') is not None:
        dept = Department.objects.get(pk=edits['department_id'], cafe=cafe)
    date_val = _parse_date_bound(edits.get('date'), 'date', end_of_day=False)
    if date_val is None:
        raise ValueError('edits.date is required.')
    description = str(edits.get('description') or '')
    lines_kwargs: list[dict[str, Any]] = []
    for line in edits.get('lines') or []:
        lines_kwargs.append({
            'product_id': int(line['product_id']),
            'unit_id': int(line['unit_id']) if line.get('unit_id') is not None else None,
            'base_quantity': Decimal(str(line['base_quantity'])),
            'unit_price': Decimal(str(line.get('unit_price', '0'))),
            'description': str(line.get('description') or ''),
        })
    return source_wh, dest_wh, dept, date_val, description, lines_kwargs


def _execute_voucher_fix(pending, approving_user) -> dict[str, Any]:
    """Execute an approved voucher_fix proposal through Syntel's real domain services."""
    payload = pending.payload_json or {}
    cafe = pending.cafe
    voucher = WarehouseVoucher.objects.select_related('cafe').get(
        pk=payload['voucher_id'],
        cafe=cafe,
    )
    action = payload['action']

    if action == 'edit_finalized':
        source_wh, dest_wh, dept, date_val, description, lines_kwargs = _resolve_edit_objects(
            cafe, payload['edits']
        )
        res = edit_finalized_voucher(
            voucher,
            source_warehouse=source_wh,
            destination_warehouse=dest_wh,
            department=dept,
            date=date_val,
            description=description,
            lines=lines_kwargs,
            edited_by=approving_user,
            edit_reason=pending.reason,
        )
        return {
            'action': 'edit_finalized',
            'voucher_id': res.voucher.id,
            'voucher_number': res.voucher.voucher_number,
            'changed_stock': res.changed_stock,
            'stock_transaction_ids': [tx.id for tx in res.stock_transactions],
        }

    if action == 'reverse':
        res = reverse_voucher(
            voucher,
            created_by=approving_user,
            description=pending.reason,
        )
        return {
            'action': 'reverse',
            'original_voucher_id': voucher.id,
            'reversal_voucher_id': res.voucher.id,
            'reversal_voucher_number': res.voucher.voucher_number,
            'stock_transaction_ids': [tx.id for tx in res.stock_transactions],
        }

    if action == 'edit_draft':
        source_wh, dest_wh, dept, date_val, description, lines_kwargs = _resolve_edit_objects(
            cafe, payload['edits']
        )
        with transaction.atomic():
            v = (
                WarehouseVoucher.objects.select_for_update(of=('self',))
                .get(pk=voucher.pk, cafe=cafe)
            )
            if v.status not in ('draft', 'submitted'):
                raise ValueError('فقط حواله‌های پیش‌نویس یا ثبت‌شده با edit_draft قابل ویرایش هستند.')
            v.source_warehouse = source_wh
            v.destination_warehouse = dest_wh
            v.department = dept
            v.date = date_val
            v.description = description
            v.full_clean(
                exclude=['voucher_number', 'status', 'created_by', 'approver', 'approved_at']
            )
            v.save()

            v.items.all().delete()
            for line in lines_kwargs:
                item = WarehouseVoucherItem(voucher=v, **line)
                item.full_clean()
                item.save()

        return {
            'action': 'edit_draft',
            'voucher_id': v.id,
            'voucher_number': v.voucher_number,
            'item_count': len(lines_kwargs),
        }

    raise ValueError(f'Unsupported voucher_fix action: {action}')


def _propose_voucher_fix_handler(
    ctx: McpAuthContext,
    arguments: dict[str, Any],
    base_url: str,
) -> dict[str, Any]:
    cafe_code = arguments.get('cafe_code')
    cafe = resolve_cafe_for_operation(str(cafe_code or ''), ctx.is_global, ctx.allowed_cafe_ids)

    voucher_id = _parse_int_arg(arguments.get('voucher_id'), 'voucher_id')
    if voucher_id is None:
        raise ValueError('voucher_id is required.')

    action = str(arguments.get('action') or '').strip()
    if action not in VALID_VOUCHER_FIX_ACTIONS:
        raise ValueError(
            f'action must be one of: {", ".join(VALID_VOUCHER_FIX_ACTIONS)}.'
        )

    reason = str(arguments.get('reason') or '').strip()
    if not reason:
        raise ValueError('reason is required.')

    voucher = (
        WarehouseVoucher.objects.filter(pk=voucher_id, cafe=cafe)
        .select_related('source_warehouse', 'destination_warehouse', 'department', 'reverses')
        .prefetch_related('items__product__unit', 'items__stock_item__product__unit', 'items__unit')
        .first()
    )
    if voucher is None:
        raise ValueError(f'WarehouseVoucher #{voucher_id} was not found in cafe "{cafe.code}".')

    if action in ('edit_finalized', 'reverse'):
        if voucher.status != 'finalized' or voucher.reversed_at is not None or voucher.reverses_id is not None:
            raise ValueError(
                f'Action "{action}" requires a finalized, non-reversed, non-reversal voucher '
                f'(current status: {voucher.status}).'
            )
    elif action == 'edit_draft':
        if voucher.status not in ('draft', 'submitted'):
            raise ValueError(
                f'Action "edit_draft" requires a draft or submitted voucher '
                f'(current status: {voucher.status}).'
            )

    current_items = list(voucher.items.all().order_by('id'))
    warnings: list[str] = []
    diff: list[dict[str, Any]] = []
    payload: dict[str, Any] = {
        'voucher_id': voucher.id,
        'action': action,
    }

    if action == 'reverse':
        old_lines = [
            (
                item.product_id or item.stock_item.product_id,
                item.base_quantity,
            )
            for item in current_items
            if item.product_id or (item.stock_item_id and item.stock_item)
        ]
        orig_deltas = _compute_voucher_movement_deltas(
            voucher.voucher_type,
            voucher.source_warehouse_id,
            voucher.destination_warehouse_id,
            old_lines,
        )
        reverse_deltas = {k: -v for k, v in orig_deltas.items()}
        stock_preview = _build_stock_delta_preview(voucher.voucher_type, reverse_deltas, warnings)
        diff.append({
            'entity': 'WarehouseVoucher',
            'id': voucher.id,
            'voucher_number': voucher.voucher_number,
            'action': 'reverse',
            'before': {
                'status': voucher.status,
                'items': _serialize_voucher_items(current_items),
            },
            'after': {
                'status': 'reversed',
                'stock_deltas': stock_preview,
            },
        })
        human_summary = (
            f'برگشت حواله {voucher.voucher_number} ({voucher.get_voucher_type_display()}) '
            f'در کافه {cafe.name}'
        )
        record_count = 1
    else:
        raw_edits = arguments.get('edits')
        if not isinstance(raw_edits, dict):
            raise ValueError(f'edits dictionary is required for action "{action}".')

        source_wh_id = (
            _parse_int_arg(raw_edits.get('source_warehouse_id'), 'source_warehouse_id')
            if 'source_warehouse_id' in raw_edits
            else voucher.source_warehouse_id
        )
        dest_wh_id = (
            _parse_int_arg(raw_edits.get('destination_warehouse_id'), 'destination_warehouse_id')
            if 'destination_warehouse_id' in raw_edits
            else voucher.destination_warehouse_id
        )
        dept_id = (
            _parse_int_arg(raw_edits.get('department_id'), 'department_id')
            if 'department_id' in raw_edits
            else voucher.department_id
        )

        source_wh = None
        if source_wh_id is not None:
            source_wh = Warehouse.objects.filter(pk=source_wh_id, cafe=cafe).first()
            if source_wh is None:
                raise ValueError(f'source_warehouse_id #{source_wh_id} does not belong to cafe "{cafe.code}".')

        dest_wh = None
        if dest_wh_id is not None:
            dest_wh = Warehouse.objects.filter(pk=dest_wh_id, cafe=cafe).first()
            if dest_wh is None:
                raise ValueError(f'destination_warehouse_id #{dest_wh_id} does not belong to cafe "{cafe.code}".')

        dept = None
        if dept_id is not None:
            dept = Department.objects.filter(pk=dept_id, cafe=cafe).first()
            if dept is None:
                raise ValueError(f'department_id #{dept_id} does not belong to cafe "{cafe.code}".')

        if 'date' in raw_edits and raw_edits['date'] is not None:
            new_date = _parse_date_bound(raw_edits['date'], 'date', end_of_day=False)
        else:
            new_date = voucher.date

        new_desc = (
            str(raw_edits['description'])
            if 'description' in raw_edits and raw_edits['description'] is not None
            else voucher.description
        )

        # Dry-run header validation on unsaved instance (NEVER calls .save())
        candidate_voucher = WarehouseVoucher(
            cafe=cafe,
            voucher_type=voucher.voucher_type,
            status=voucher.status,
            voucher_number=voucher.voucher_number,
            source_warehouse=source_wh,
            destination_warehouse=dest_wh,
            department=dept,
            date=new_date,
            description=new_desc,
            reverses=voucher.reverses,
        )
        candidate_voucher.full_clean(
            exclude=['voucher_number', 'status', 'created_by', 'approver', 'approved_at']
        )

        # Parse & validate lines (or keep existing lines if omitted)
        normalized_lines: list[dict[str, Any]] = []
        after_items_preview: list[dict[str, Any]] = []
        if 'lines' in raw_edits and raw_edits['lines'] is not None:
            raw_lines = raw_edits['lines']
            if not isinstance(raw_lines, list) or not raw_lines:
                raise ValueError('edits.lines must be a non-empty list of line objects.')
            for idx, line in enumerate(raw_lines):
                if not isinstance(line, dict):
                    raise ValueError(f'edits.lines[{idx}] must be an object.')
                pid = _parse_int_arg(line.get('product_id'), f'lines[{idx}].product_id')
                if pid is None:
                    raise ValueError(f'edits.lines[{idx}].product_id is required.')
                prod = Product.objects.select_related('unit').filter(pk=pid, cafe=cafe).first()
                if prod is None:
                    raise ValueError(f'Product #{pid} does not belong to cafe "{cafe.code}".')

                raw_uid = line.get('unit_id')
                if raw_uid is not None:
                    uid = _parse_int_arg(raw_uid, f'lines[{idx}].unit_id')
                    unit = Unit.objects.filter(pk=uid).filter(Q(cafe=cafe) | Q(cafe__isnull=True)).first()
                    if unit is None:
                        raise ValueError(f'Unit #{uid} does not belong to cafe "{cafe.code}".')
                else:
                    unit = prod.unit

                if action == 'edit_finalized':
                    if unit is None:
                        raise ValueError(
                            f'edits.lines[{idx}] for product "{prod.name}" requires a unit for edit_finalized.'
                        )
                    if prod.unit is not None and not units_are_compatible(unit, prod.unit):
                        raise ValueError(
                            f'Unit "{unit.name}" is incompatible with product "{prod.name}" unit "{prod.unit.name}".'
                        )
                elif unit is not None and prod.unit is not None and not units_are_compatible(unit, prod.unit):
                    warnings.append(
                        f'واحد انتخابی «{unit.name}» برای محصول «{prod.name}» با واحد اصلی محصول «{prod.unit.name}» هم‌خانواده نیست.'
                    )

                raw_qty = line.get('quantity') if 'quantity' in line else line.get('base_quantity')
                qty = _parse_decimal_arg(raw_qty, f'lines[{idx}].quantity', allow_zero=False, allow_negative=False)
                unit_price = (
                    _parse_decimal_arg(line.get('unit_price'), f'lines[{idx}].unit_price', allow_zero=True, allow_negative=False)
                    if line.get('unit_price') is not None
                    else Decimal('0')
                )
                line_desc = str(line.get('description') or '')

                candidate_item = WarehouseVoucherItem(
                    product=prod,
                    unit=unit,
                    base_quantity=qty,
                    unit_price=unit_price,
                    description=line_desc,
                )
                candidate_item.full_clean(exclude=['voucher'])

                normalized_lines.append({
                    'product_id': prod.id,
                    'unit_id': unit.id if unit is not None else None,
                    'base_quantity': str(qty),
                    'unit_price': str(unit_price),
                    'description': line_desc,
                })
                after_items_preview.append({
                    'product_id': prod.id,
                    'product_name': prod.name,
                    'unit': unit.name if unit is not None else None,
                    'base_quantity': str(qty),
                    'unit_price': str(unit_price),
                    'description': line_desc,
                })
        else:
            if not current_items:
                raise ValueError('Voucher has no items and edits.lines was not provided.')
            for item in current_items:
                prod = _resolve_item_product(item)
                if prod is None:
                    raise ValueError(f'Existing voucher item #{item.id} has no product.')
                unit = item.unit or prod.unit
                if action == 'edit_finalized':
                    if unit is None:
                        raise ValueError(
                            f'Existing voucher item #{item.id} for product "{prod.name}" has no unit for edit_finalized.'
                        )
                    if prod.unit is not None and not units_are_compatible(unit, prod.unit):
                        raise ValueError(
                            f'Unit "{unit.name}" on existing item #{item.id} is incompatible with product "{prod.name}" unit "{prod.unit.name}".'
                        )
                normalized_lines.append({
                    'product_id': prod.id,
                    'unit_id': unit.id if unit is not None else None,
                    'base_quantity': str(item.base_quantity),
                    'unit_price': str(item.unit_price),
                    'description': item.description,
                })
                after_items_preview.append({
                    'product_id': prod.id,
                    'product_name': prod.name,
                    'unit': unit.name if unit is not None else None,
                    'base_quantity': str(item.base_quantity),
                    'unit_price': str(item.unit_price),
                    'description': item.description,
                })

        payload['edits'] = {
            'source_warehouse_id': source_wh_id,
            'destination_warehouse_id': dest_wh_id,
            'department_id': dept_id,
            'date': new_date.isoformat() if new_date is not None else None,
            'description': new_desc,
            'lines': normalized_lines,
        }

        stock_preview: list[dict[str, Any]] = []
        if action == 'edit_finalized':
            old_line_pairs = [
                (
                    item.product_id or item.stock_item.product_id,
                    item.base_quantity,
                )
                for item in current_items
                if item.product_id or (item.stock_item_id and item.stock_item)
            ]
            new_line_pairs = [
                (int(l['product_id']), Decimal(l['base_quantity']))
                for l in normalized_lines
            ]
            old_deltas = _compute_voucher_movement_deltas(
                voucher.voucher_type,
                voucher.source_warehouse_id,
                voucher.destination_warehouse_id,
                old_line_pairs,
            )
            new_deltas = _compute_voucher_movement_deltas(
                voucher.voucher_type,
                source_wh_id,
                dest_wh_id,
                new_line_pairs,
            )
            net_diff: dict[tuple[int, int], Decimal] = {}
            for key in sorted(set(old_deltas.keys()) | set(new_deltas.keys())):
                delta = new_deltas.get(key, Decimal('0')) - old_deltas.get(key, Decimal('0'))
                if delta != 0:
                    net_diff[key] = delta
            stock_preview = _build_stock_delta_preview(voucher.voucher_type, net_diff, warnings)

        diff.append({
            'entity': 'WarehouseVoucher',
            'id': voucher.id,
            'voucher_number': voucher.voucher_number,
            'action': action,
            'before': {
                'source_warehouse_id': voucher.source_warehouse_id,
                'destination_warehouse_id': voucher.destination_warehouse_id,
                'department_id': voucher.department_id,
                'date': voucher.date.isoformat() if voucher.date else None,
                'description': voucher.description,
                'items': _serialize_voucher_items(current_items),
            },
            'after': {
                'source_warehouse_id': source_wh_id,
                'destination_warehouse_id': dest_wh_id,
                'department_id': dept_id,
                'date': new_date.isoformat() if new_date else None,
                'description': new_desc,
                'items': after_items_preview,
                'stock_deltas': stock_preview,
            },
        })
        label = 'ویرایش حواله نهایی‌شده' if action == 'edit_finalized' else 'ویرایش حواله پیش‌نویس'
        human_summary = (
            f'{label} {voucher.voucher_number} ({len(normalized_lines)} قلم) در کافه {cafe.name}'
        )
        record_count = 1 + len(normalized_lines)

    expected_hash = _voucher_state_hash(payload, cafe)
    return create_pending_change(
        ctx,
        proposal_type='voucher_fix',
        cafe=cafe,
        reason=reason,
        human_summary=human_summary,
        payload=payload,
        diff=diff,
        warnings=warnings,
        record_count=record_count,
        expected_state_hash=expected_hash,
        base_url=base_url,
    )


def _build_stock_delta_preview(
    voucher_type: str,
    net_diff: dict[tuple[int, int], Decimal],
    warnings: list[str],
) -> list[dict[str, Any]]:
    if not net_diff:
        return []
    product_ids = {pid for pid, _ in net_diff}
    warehouse_ids = {wid for _, wid in net_diff}
    stock_map = {
        (si.product_id, si.warehouse_id): si
        for si in StockItem.objects.filter(
            product_id__in=product_ids,
            warehouse_id__in=warehouse_ids,
        ).select_related('product', 'warehouse')
    }
    wh_map = {w.id: w for w in Warehouse.objects.filter(id__in=warehouse_ids)}
    prod_map = {p.id: p for p in Product.objects.filter(id__in=product_ids)}

    preview: list[dict[str, Any]] = []
    for (pid, wid), delta in sorted(net_diff.items()):
        si = stock_map.get((pid, wid))
        current_qty = si.quantity if si is not None else Decimal('0')
        projected_qty = current_qty + delta
        wh = wh_map.get(wid)
        prod = prod_map.get(pid)
        allow_negative = (
            voucher_type in ALLOW_NEGATIVE_STOCK
            or bool(wh and wh.allow_negative_stock)
        )
        if delta < 0 and not allow_negative and projected_qty < 0:
            warnings.append(
                f'موجودی «{prod.name if prod else pid}» در انبار «{wh.name if wh else wid}» '
                f'برای کاهش {-delta} کافی نیست (موجودی فعلی: {current_qty}).'
            )
        preview.append({
            'product_id': pid,
            'product_name': prod.name if prod else None,
            'warehouse_id': wid,
            'warehouse_name': wh.name if wh else None,
            'current_quantity': str(current_qty),
            'delta': str(delta),
            'projected_quantity': str(projected_qty),
        })
    return preview


def register_voucher_tools() -> None:
    """Register warehouse voucher diagnostic and write-proposal MCP tools."""
    register_proposal_handler(
        'voucher_fix',
        _execute_voucher_fix,
        _voucher_state_hash,
        requires_backup=True,
    )
    register_tool(
        McpToolSpec(
            name='diagnose_vouchers',
            description=(
                'Inspect warehouse vouchers in a cafe for stock transaction mismatches, '
                'invalid values, stale pending vouchers, and possible duplicates.'
            ),
            input_schema={
                'type': 'object',
                'properties': {
                    'cafe_code': {'type': 'string', 'description': 'Target cafe code.'},
                    'checks': {
                        'type': 'array',
                        'items': {'type': 'string', 'enum': list(ALL_VOUCHER_CHECKS)},
                        'description': 'Subset of checks to run (defaults to all 4).',
                    },
                    'date_from': {'type': 'string', 'description': 'ISO date or datetime lower bound.'},
                    'date_to': {'type': 'string', 'description': 'ISO date or datetime upper bound.'},
                    'warehouse_id': {'type': 'integer', 'description': 'Filter by source or destination warehouse ID.'},
                    'product_id': {'type': 'integer', 'description': 'Filter by product ID in voucher items.'},
                    'search': {'type': 'string', 'description': 'Search voucher_number or description.'},
                    'stale_days': {'type': 'integer', 'default': 7, 'minimum': 0},
                    'limit': {'type': 'integer', 'default': 50, 'minimum': 1, 'maximum': 200},
                },
                'required': ['cafe_code'],
            },
            handler=_diagnose_vouchers_handler,
            requires_write=False,
            annotations=dict(_READ_ONLY_ANNOTATIONS),
        )
    )
    register_tool(
        McpToolSpec(
            name='propose_voucher_fix',
            description=(
                'Stage a domain-safe warehouse voucher fix proposal (edit_finalized, reverse, or edit_draft) '
                'for out-of-band human approval. Never mutates the database directly.'
            ),
            input_schema={
                'type': 'object',
                'properties': {
                    'cafe_code': {'type': 'string', 'description': 'Target cafe code.'},
                    'voucher_id': {'type': 'integer', 'description': 'WarehouseVoucher ID.'},
                    'action': {
                        'type': 'string',
                        'enum': list(VALID_VOUCHER_FIX_ACTIONS),
                        'description': 'Voucher fix action: edit_finalized, reverse, or edit_draft.',
                    },
                    'reason': {'type': 'string', 'description': 'Human-readable justification for this fix.'},
                    'edits': {
                        'type': 'object',
                        'description': 'Header/line edits (required for edit_finalized and edit_draft).',
                        'properties': {
                            'source_warehouse_id': {'type': ['integer', 'null']},
                            'destination_warehouse_id': {'type': ['integer', 'null']},
                            'department_id': {'type': ['integer', 'null']},
                            'date': {'type': 'string'},
                            'description': {'type': 'string'},
                            'lines': {
                                'type': 'array',
                                'items': {
                                    'type': 'object',
                                    'properties': {
                                        'product_id': {'type': 'integer'},
                                        'unit_id': {'type': ['integer', 'null']},
                                        'quantity': {'type': ['string', 'number']},
                                        'unit_price': {'type': ['string', 'number']},
                                        'description': {'type': 'string'},
                                    },
                                    'required': ['product_id', 'quantity'],
                                },
                            },
                        },
                    },
                },
                'required': ['cafe_code', 'voucher_id', 'action', 'reason'],
            },
            handler=_propose_voucher_fix_handler,
            requires_write=True,
            annotations=dict(_WRITE_PROPOSAL_ANNOTATIONS),
        )
    )
