"""Read-only warehouse voucher diagnostic MCP tool (write proposal added in Task 9)."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, time, timedelta
from typing import Any

from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from mcp_bridge.auth import McpAuthContext
from mcp_bridge.policy import resolve_cafe_for_operation
from mcp_bridge.protocol import McpToolSpec, register_tool
from purchases.models import WarehouseVoucher, WarehouseVoucherItem
from purchases.services.units import units_are_compatible

_READ_ONLY_ANNOTATIONS = {'readOnlyHint': True, 'destructiveHint': False}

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


def register_voucher_tools() -> None:
    """Register warehouse voucher diagnostic MCP tools."""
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
