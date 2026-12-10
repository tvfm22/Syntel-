"""Domain-safe write-proposal MCP tools for Products and COGS Recipes."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models import Q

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
    Category,
    KukerItem,
    KukerRecipeLine,
    Product,
    Unit,
    Warehouse,
)
from purchases.services.inventory import sync_product_unit_on_inventory
from purchases.services.product_sync import sync_product, sync_raw_material, unique_item_key

_WRITE_PROPOSAL_ANNOTATIONS = {'readOnlyHint': False, 'destructiveHint': False}

PRODUCT_EDITABLE_FIELDS = frozenset({
    'name',
    'category_id',
    'unit_id',
    'min_stock',
    'shelf_life_days',
    'destination_warehouse_id',
    'usage_location',
    'description',
    'is_active',
    'base_unit_price',
    'smallest_unit',
})

RECIPE_ITEM_EDITABLE_FIELDS = frozenset({
    'name',
    'category',
    'group',
    'out_qty',
    'out_unit',
    'price',
})


def _parse_int(value: Any, name: str, *, allow_none: bool = False) -> int | None:
    if value is None:
        if allow_none:
            return None
        raise ValueError(f'{name} is required.')
    if isinstance(value, bool):
        raise ValueError(f'Invalid integer for {name}.')
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f'Invalid integer for {name}.') from exc


def _parse_decimal(
    value: Any,
    name: str,
    *,
    allow_none: bool = False,
    allow_zero: bool = True,
    allow_negative: bool = False,
) -> Decimal | None:
    if value is None or value == '':
        if allow_none:
            return None
        raise ValueError(f'{name} is required.')
    if isinstance(value, bool):
        raise ValueError(f'Invalid decimal for {name}.')
    try:
        dec = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f'Invalid decimal for {name}.') from exc
    if not dec.is_finite():
        raise ValueError(f'Invalid decimal for {name}.')
    if not allow_negative and dec < 0:
        raise ValueError(f'{name} must be non-negative.')
    if not allow_zero and dec == 0:
        raise ValueError(f'{name} must be greater than zero.')
    return dec


def _parse_bool(value: Any, name: str) -> bool:
    if isinstance(value, bool):
        return value
    raise ValueError(f'{name} must be a boolean.')


def _serialize_product(product: Product) -> dict[str, Any]:
    return {
        'id': product.id,
        'name': product.name,
        'category_id': product.category_id,
        'unit_id': product.unit_id,
        'min_stock': product.min_stock,
        'shelf_life_days': product.shelf_life_days,
        'destination_warehouse_id': product.destination_warehouse_id,
        'usage_location': product.usage_location,
        'description': product.description,
        'is_active': product.is_active,
        'base_unit_price': str(product.base_unit_price) if product.base_unit_price is not None else None,
        'smallest_unit': product.smallest_unit,
    }


def _normalize_product_data(raw_data: Any, cafe: Cafe, *, is_create: bool) -> dict[str, Any]:
    if not isinstance(raw_data, dict):
        raise ValueError('data must be an object.')
    unknown = sorted(set(raw_data.keys()) - PRODUCT_EDITABLE_FIELDS)
    if unknown:
        raise ValueError(f'Unsupported product field(s): {", ".join(unknown)}')

    cleaned: dict[str, Any] = {}
    if 'name' in raw_data:
        name = str(raw_data['name'] or '').strip()
        if not name:
            raise ValueError('Product name cannot be empty.')
        cleaned['name'] = name
    elif is_create:
        raise ValueError('Product name is required for create.')

    if 'category_id' in raw_data:
        cat_id = _parse_int(raw_data['category_id'], 'category_id', allow_none=True)
        if cat_id is not None:
            if not Category.objects.filter(pk=cat_id).filter(Q(cafe=cafe) | Q(cafe__isnull=True)).exists():
                raise ValueError(f'Category #{cat_id} does not belong to cafe "{cafe.code}".')
        cleaned['category_id'] = cat_id

    if 'unit_id' in raw_data:
        unit_id = _parse_int(raw_data['unit_id'], 'unit_id', allow_none=True)
        if unit_id is not None:
            if not Unit.objects.filter(pk=unit_id).filter(Q(cafe=cafe) | Q(cafe__isnull=True)).exists():
                raise ValueError(f'Unit #{unit_id} does not belong to cafe "{cafe.code}".')
        cleaned['unit_id'] = unit_id

    if 'destination_warehouse_id' in raw_data:
        wh_id = _parse_int(raw_data['destination_warehouse_id'], 'destination_warehouse_id', allow_none=True)
        if wh_id is not None:
            if not Warehouse.objects.filter(pk=wh_id, cafe=cafe).exists():
                raise ValueError(f'Warehouse #{wh_id} does not belong to cafe "{cafe.code}".')
        cleaned['destination_warehouse_id'] = wh_id

    if 'min_stock' in raw_data:
        val = _parse_int(raw_data['min_stock'], 'min_stock', allow_none=False)
        assert val is not None
        if val < 0:
            raise ValueError('min_stock must be >= 0.')
        cleaned['min_stock'] = val

    if 'shelf_life_days' in raw_data:
        val = _parse_int(raw_data['shelf_life_days'], 'shelf_life_days', allow_none=True)
        if val is not None and val < 0:
            raise ValueError('shelf_life_days must be >= 0.')
        cleaned['shelf_life_days'] = val

    if 'usage_location' in raw_data:
        cleaned['usage_location'] = str(raw_data['usage_location'] or '').strip()

    if 'description' in raw_data:
        cleaned['description'] = str(raw_data['description'] or '')

    if 'is_active' in raw_data:
        cleaned['is_active'] = _parse_bool(raw_data['is_active'], 'is_active')

    if 'base_unit_price' in raw_data:
        dec = _parse_decimal(
            raw_data['base_unit_price'],
            'base_unit_price',
            allow_none=True,
            allow_zero=True,
            allow_negative=False,
        )
        cleaned['base_unit_price'] = str(dec) if dec is not None else None

    if 'smallest_unit' in raw_data:
        cleaned['smallest_unit'] = str(raw_data['smallest_unit'] or '').strip()

    return cleaned


def _apply_product_fields_to_instance(instance: Product, data: dict[str, Any]) -> None:
    for key, val in data.items():
        if key == 'base_unit_price':
            instance.base_unit_price = Decimal(val) if val is not None else None
        else:
            setattr(instance, key, val)


def _product_changes_state_hash(payload: dict[str, Any], cafe: Cafe | None) -> str:
    """Hash current DB state of every targeted product ID and existing names for creates."""
    operations = payload.get('operations') or []
    target_ids: set[int] = set()
    create_names: set[str] = set()
    for op in operations:
        if not isinstance(op, dict):
            continue
        if op.get('op') in ('update', 'deactivate') and isinstance(op.get('id'), int):
            target_ids.add(op['id'])
        elif op.get('op') == 'create':
            name = (op.get('data') or {}).get('name')
            if isinstance(name, str) and name:
                create_names.add(name)

    products_state: list[dict[str, Any]] = []
    if target_ids:
        qs = Product.objects.filter(id__in=target_ids)
        if cafe is not None:
            qs = qs.filter(cafe=cafe)
        linked_map = {
            ki.product_id: (ki.id, ki.name, str(ki.price) if ki.price is not None else None, ki.out_unit)
            for ki in KukerItem.objects.filter(product_id__in=target_ids)
        }
        for prod in qs.order_by('id'):
            entry = _serialize_product(prod)
            entry['linked_kuker_item'] = linked_map.get(prod.id)
            products_state.append(entry)

    existing_create_names: list[str] = []
    if create_names:
        qs_names = Product.objects.filter(name__in=create_names)
        if cafe is not None:
            qs_names = qs_names.filter(cafe=cafe)
        existing_create_names = list(qs_names.order_by('name').values_list('name', flat=True))

    return compute_canonical_hash({
        'products': products_state,
        'existing_create_names': existing_create_names,
    })


def _execute_product_changes(pending, approving_user) -> dict[str, Any]:
    """Execute approved product_changes proposal inside transaction.atomic()."""
    payload = pending.payload_json or {}
    cafe = pending.cafe
    operations = payload.get('operations') or []

    created_ids: list[int] = []
    updated_ids: list[int] = []
    deactivated_ids: list[int] = []
    unit_sync_counts: dict[str, Any] = {}
    cogs_synced_ids: list[int] = []

    with transaction.atomic():
        for op in operations:
            kind = op['op']
            if kind == 'create':
                data = op['data']
                product = Product(cafe=cafe)
                _apply_product_fields_to_instance(product, data)
                product.full_clean()
                product.save()
                created_ids.append(product.id)
                if product.base_unit_price is not None:
                    if sync_product(product) is not None:
                        cogs_synced_ids.append(product.id)

            elif kind == 'update':
                product = (
                    Product.objects.select_for_update(of=('self',))
                    .select_related('unit')
                    .get(pk=op['id'], cafe=cafe)
                )
                old_unit = product.unit
                old_unit_id = product.unit_id
                old_name = product.name
                old_price = product.base_unit_price

                _apply_product_fields_to_instance(product, op['data'])
                product.full_clean()
                product.save()
                updated_ids.append(product.id)

                if product.unit_id != old_unit_id and product.unit_id is not None:
                    new_unit = Unit.objects.get(pk=product.unit_id)
                    counts = sync_product_unit_on_inventory(
                        product,
                        old_unit=old_unit,
                        new_unit=new_unit,
                    )
                    unit_sync_counts[str(product.id)] = counts

                has_linked = KukerItem.objects.filter(cafe=cafe, product=product).exists()
                if (
                    product.base_unit_price != old_price
                    or product.name != old_name
                    or (has_linked and (product.unit_id != old_unit_id or 'smallest_unit' in op['data']))
                ):
                    if sync_product(product) is not None:
                        cogs_synced_ids.append(product.id)

            elif kind == 'deactivate':
                product = Product.objects.select_for_update(of=('self',)).get(pk=op['id'], cafe=cafe)
                product.is_active = False
                product.save(update_fields=['is_active', 'updated_at'])
                deactivated_ids.append(product.id)

            else:
                raise ValueError(f'Unsupported product operation: {kind}')

    return {
        'created_ids': created_ids,
        'updated_ids': updated_ids,
        'deactivated_ids': deactivated_ids,
        'unit_sync_counts': unit_sync_counts,
        'cogs_synced_ids': cogs_synced_ids,
    }


def _propose_product_changes_handler(
    ctx: McpAuthContext,
    arguments: dict[str, Any],
    base_url: str,
) -> dict[str, Any]:
    cafe_code = arguments.get('cafe_code')
    cafe = resolve_cafe_for_operation(str(cafe_code or ''), ctx.is_global, ctx.allowed_cafe_ids)

    reason = str(arguments.get('reason') or '').strip()
    if not reason:
        raise ValueError('reason is required.')

    raw_ops = arguments.get('operations')
    if not isinstance(raw_ops, list) or not raw_ops:
        raise ValueError('operations must be a non-empty list.')

    max_batch = int(getattr(settings, 'MCP_MAX_BATCH_ROWS', 500))
    if len(raw_ops) > max_batch:
        raise ValueError(f'operations count ({len(raw_ops)}) exceeds maximum batch size ({max_batch}).')

    normalized_ops: list[dict[str, Any]] = []
    diff: list[dict[str, Any]] = []
    warnings: list[str] = []
    seen_create_names: set[str] = set()

    for idx, raw_op in enumerate(raw_ops):
        if not isinstance(raw_op, dict):
            raise ValueError(f'operations[{idx}] must be an object.')
        kind = str(raw_op.get('op') or '').strip()
        if kind not in ('create', 'update', 'deactivate'):
            raise ValueError(f'operations[{idx}].op must be create, update, or deactivate.')

        if kind == 'create':
            data = _normalize_product_data(raw_op.get('data'), cafe, is_create=True)
            name = data['name']
            if name in seen_create_names:
                raise ValueError(f'Duplicate product name "{name}" in operations batch.')
            seen_create_names.add(name)

            # Dry-run validation on unsaved Product instance (never calls .save())
            candidate = Product(cafe=cafe)
            _apply_product_fields_to_instance(candidate, data)
            candidate.full_clean()

            normalized_ops.append({'op': 'create', 'data': data})
            diff.append({
                'entity': 'Product',
                'op': 'create',
                'before': None,
                'after': data,
            })

        elif kind == 'update':
            prod_id = _parse_int(raw_op.get('id'), f'operations[{idx}].id')
            product = (
                Product.objects.select_related('unit', 'category', 'destination_warehouse')
                .filter(pk=prod_id, cafe=cafe)
                .first()
            )
            if product is None:
                raise ValueError(f'Product #{prod_id} was not found in cafe "{cafe.code}".')

            data = _normalize_product_data(raw_op.get('data'), cafe, is_create=False)
            if not data:
                raise ValueError(f'operations[{idx}].data must contain at least one field to update.')

            before_snapshot = _serialize_product(product)

            # Clone into unsaved in-memory instance with same pk so full_clean() never mutates DB
            candidate = Product(
                pk=product.pk,
                cafe=cafe,
                name=product.name,
                category_id=product.category_id,
                unit_id=product.unit_id,
                min_stock=product.min_stock,
                current_stock=product.current_stock,
                shelf_life_days=product.shelf_life_days,
                destination_warehouse_id=product.destination_warehouse_id,
                usage_location=product.usage_location,
                description=product.description,
                is_active=product.is_active,
                base_unit_price=product.base_unit_price,
                smallest_unit=product.smallest_unit,
                is_complete=product.is_complete,
            )
            candidate._state.adding = False
            _apply_product_fields_to_instance(candidate, data)
            candidate.full_clean()

            after_snapshot = _serialize_product(candidate)

            if 'unit_id' in data and data['unit_id'] != product.unit_id and data['unit_id'] is not None:
                warnings.append(
                    f'تغییر واحد محصول «{product.name}» باعث همگام‌سازی و تبدیل خودکار مقادیر موجودی انبار و حواله‌ها از طریق sync_product_unit_on_inventory می‌شود.'
                )

            has_linked = KukerItem.objects.filter(cafe=cafe, product=product).exists()
            price_changed = (
                'base_unit_price' in data
                and after_snapshot['base_unit_price'] != before_snapshot['base_unit_price']
            )
            name_changed = 'name' in data and candidate.name != product.name
            if price_changed or name_changed or has_linked:
                warnings.append(
                    f'تغییر محصول «{product.name}» با قلم ماده اولیه مرتبط در بهای تمام‌شده (COGS) از طریق sync_product همگام‌سازی می‌شود.'
                )

            normalized_ops.append({'op': 'update', 'id': product.id, 'data': data})
            diff.append({
                'entity': 'Product',
                'op': 'update',
                'id': product.id,
                'before': before_snapshot,
                'after': after_snapshot,
            })

        elif kind == 'deactivate':
            prod_id = _parse_int(raw_op.get('id'), f'operations[{idx}].id')
            product = Product.objects.filter(pk=prod_id, cafe=cafe).first()
            if product is None:
                raise ValueError(f'Product #{prod_id} was not found in cafe "{cafe.code}".')

            normalized_ops.append({'op': 'deactivate', 'id': product.id})
            diff.append({
                'entity': 'Product',
                'op': 'deactivate',
                'id': product.id,
                'before': {'name': product.name, 'is_active': product.is_active},
                'after': {'name': product.name, 'is_active': False},
            })

    payload = {'operations': normalized_ops}
    expected_hash = _product_changes_state_hash(payload, cafe)
    human_summary = f'پیشنهاد تغییر محصولات ({len(normalized_ops)} عملیات) در کافه {cafe.name}'

    return create_pending_change(
        ctx,
        proposal_type='product_changes',
        cafe=cafe,
        reason=reason,
        human_summary=human_summary,
        payload=payload,
        diff=diff,
        warnings=warnings,
        record_count=len(normalized_ops),
        expected_state_hash=expected_hash,
        base_url=base_url,
    )


# ---------------------------------------------------------------------------
# Recipe & KukerItem proposal tool
# ---------------------------------------------------------------------------


def _serialize_kuker_item(item: KukerItem) -> dict[str, Any]:
    return {
        'id': item.id,
        'name': item.name,
        'key': item.key,
        'kind': item.kind,
        'category': item.category,
        'group': item.group,
        'out_qty': str(item.out_qty) if item.out_qty is not None else None,
        'out_unit': item.out_unit,
        'price': str(item.price) if item.price is not None else None,
        'product_id': item.product_id,
    }


def _serialize_recipe_line(line: KukerRecipeLine) -> dict[str, Any]:
    return {
        'id': line.id,
        'item_id': line.item_id,
        'material_id': line.material_id,
        'quantity': str(line.quantity),
        'unit': line.unit,
        'fee': str(line.fee) if line.fee is not None else None,
    }


def _recipe_changes_state_hash(payload: dict[str, Any], cafe: Cafe | None) -> str:
    """Hash current KukerItem fields and KukerRecipeLine rows for all referenced items/lines."""
    operations = payload.get('operations') or []
    item_ids: set[int] = set()
    line_ids: set[int] = set()

    for op in operations:
        if not isinstance(op, dict):
            continue
        kind = op.get('op')
        if kind == 'add_line':
            if isinstance(op.get('item_id'), int):
                item_ids.add(op['item_id'])
            if isinstance(op.get('material_id'), int):
                item_ids.add(op['material_id'])
        elif kind in ('update_line', 'delete_line'):
            if isinstance(op.get('line_id'), int):
                line_ids.add(op['line_id'])
        elif kind == 'update_item':
            if isinstance(op.get('item_id'), int):
                item_ids.add(op['item_id'])

    lines_qs = KukerRecipeLine.objects.all()
    if cafe is not None:
        lines_qs = lines_qs.filter(item__cafe=cafe)
    if line_ids or item_ids:
        lines_qs = lines_qs.filter(Q(id__in=line_ids) | Q(item_id__in=item_ids)).order_by('id')
    else:
        lines_qs = lines_qs.none()

    lines_list = list(lines_qs)
    for ln in lines_list:
        item_ids.add(ln.item_id)
        item_ids.add(ln.material_id)

    items_qs = KukerItem.objects.filter(id__in=item_ids)
    if cafe is not None:
        items_qs = items_qs.filter(cafe=cafe)
    items_state = [_serialize_kuker_item(it) for it in items_qs.order_by('id')]
    lines_state = [_serialize_recipe_line(ln) for ln in lines_list]

    return compute_canonical_hash({
        'items': items_state,
        'lines': lines_state,
    })


def _execute_recipe_changes(pending, approving_user) -> dict[str, Any]:
    """Execute approved recipe_changes proposal inside transaction.atomic()."""
    payload = pending.payload_json or {}
    cafe = pending.cafe
    operations = payload.get('operations') or []

    added_line_ids: list[int] = []
    updated_line_ids: list[int] = []
    deleted_line_ids: list[int] = []
    updated_item_ids: list[int] = []
    synced_product_ids: list[int] = []

    with transaction.atomic():
        for op in operations:
            kind = op['op']
            if kind == 'add_line':
                item = KukerItem.objects.get(pk=op['item_id'], cafe=cafe)
                material = KukerItem.objects.get(pk=op['material_id'], cafe=cafe)
                line = KukerRecipeLine(
                    item=item,
                    material=material,
                    quantity=Decimal(str(op['quantity'])),
                    unit=str(op.get('unit') or ''),
                    fee=Decimal(str(op['fee'])) if op.get('fee') is not None else None,
                )
                line.full_clean()
                line.save()
                added_line_ids.append(line.id)

            elif kind == 'update_line':
                line = (
                    KukerRecipeLine.objects.select_for_update(of=('self',))
                    .select_related('item')
                    .get(pk=op['line_id'], item__cafe=cafe)
                )
                if 'quantity' in op:
                    line.quantity = Decimal(str(op['quantity']))
                if 'unit' in op:
                    line.unit = str(op['unit'] or '')
                if 'fee' in op:
                    line.fee = Decimal(str(op['fee'])) if op['fee'] is not None else None
                line.full_clean()
                line.save()
                updated_line_ids.append(line.id)

            elif kind == 'delete_line':
                line = (
                    KukerRecipeLine.objects.select_for_update(of=('self',))
                    .get(pk=op['line_id'], item__cafe=cafe)
                )
                line_id = line.id
                line.delete()
                deleted_line_ids.append(line_id)

            elif kind == 'update_item':
                item = (
                    KukerItem.objects.select_for_update(of=('self',))
                    .select_related('product')
                    .get(pk=op['item_id'], cafe=cafe)
                )
                old_name = item.name
                old_price = item.price
                old_out_unit = item.out_unit

                data = op['data']
                if 'name' in data:
                    item.name = data['name']
                    if item.name != old_name:
                        item.key = unique_item_key(cafe, item.name, exclude_pk=item.pk)
                if 'category' in data:
                    item.category = data['category']
                if 'group' in data:
                    item.group = data['group']
                if 'out_qty' in data:
                    item.out_qty = Decimal(str(data['out_qty'])) if data['out_qty'] is not None else None
                if 'out_unit' in data:
                    item.out_unit = data['out_unit']
                if 'price' in data:
                    item.price = Decimal(str(data['price'])) if data['price'] is not None else None

                item.full_clean()
                item.save()
                updated_item_ids.append(item.id)

                if item.kind == KukerItem.KIND_RAW and (
                    item.price != old_price
                    or item.name != old_name
                    or item.out_unit != old_out_unit
                ):
                    _, synced_prod = sync_raw_material(item, save=True)
                    if synced_prod is not None:
                        synced_product_ids.append(synced_prod.id)
            else:
                raise ValueError(f'Unsupported recipe operation: {kind}')

    return {
        'added_line_ids': added_line_ids,
        'updated_line_ids': updated_line_ids,
        'deleted_line_ids': deleted_line_ids,
        'updated_item_ids': updated_item_ids,
        'synced_product_ids': synced_product_ids,
    }


def _propose_recipe_changes_handler(
    ctx: McpAuthContext,
    arguments: dict[str, Any],
    base_url: str,
) -> dict[str, Any]:
    cafe_code = arguments.get('cafe_code')
    cafe = resolve_cafe_for_operation(str(cafe_code or ''), ctx.is_global, ctx.allowed_cafe_ids)

    reason = str(arguments.get('reason') or '').strip()
    if not reason:
        raise ValueError('reason is required.')

    raw_ops = arguments.get('operations')
    if not isinstance(raw_ops, list) or not raw_ops:
        raise ValueError('operations must be a non-empty list.')

    max_batch = int(getattr(settings, 'MCP_MAX_BATCH_ROWS', 500))
    if len(raw_ops) > max_batch:
        raise ValueError(f'operations count ({len(raw_ops)}) exceeds maximum batch size ({max_batch}).')

    normalized_ops: list[dict[str, Any]] = []
    diff: list[dict[str, Any]] = []
    warnings: list[str] = []

    for idx, raw_op in enumerate(raw_ops):
        if not isinstance(raw_op, dict):
            raise ValueError(f'operations[{idx}] must be an object.')
        kind = str(raw_op.get('op') or '').strip()
        if kind not in ('add_line', 'update_line', 'delete_line', 'update_item'):
            raise ValueError(
                f'operations[{idx}].op must be add_line, update_line, delete_line, or update_item.'
            )

        if kind == 'add_line':
            raw_item_id = raw_op.get('item_id') if 'item_id' in raw_op else raw_op.get('parent_id')
            item_id = _parse_int(raw_item_id, f'operations[{idx}].item_id')
            material_id = _parse_int(raw_op.get('material_id'), f'operations[{idx}].material_id')
            if item_id == material_id:
                raise ValueError('A recipe item cannot reference itself as a material (item_id == material_id).')

            item = KukerItem.objects.filter(pk=item_id, cafe=cafe).first()
            if item is None:
                raise ValueError(f'KukerItem #{item_id} was not found in cafe "{cafe.code}".')
            material = KukerItem.objects.filter(pk=material_id, cafe=cafe).first()
            if material is None:
                raise ValueError(f'Material KukerItem #{material_id} was not found in cafe "{cafe.code}".')

            raw_qty = raw_op.get('quantity') if 'quantity' in raw_op else raw_op.get('qty')
            qty = _parse_decimal(
                raw_qty,
                f'operations[{idx}].quantity',
                allow_none=False,
                allow_zero=False,
                allow_negative=False,
            )
            assert qty is not None

            unit = str(raw_op.get('unit') if raw_op.get('unit') is not None else (material.out_unit or '')).strip()
            fee = (
                _parse_decimal(
                    raw_op.get('fee'),
                    f'operations[{idx}].fee',
                    allow_none=True,
                    allow_zero=True,
                    allow_negative=False,
                )
                if 'fee' in raw_op
                else None
            )

            candidate = KukerRecipeLine(
                item=item,
                material=material,
                quantity=qty,
                unit=unit,
                fee=fee,
            )
            candidate.full_clean()

            norm_op: dict[str, Any] = {
                'op': 'add_line',
                'item_id': item.id,
                'material_id': material.id,
                'quantity': str(qty),
                'unit': unit,
                'fee': str(fee) if fee is not None else None,
            }
            normalized_ops.append(norm_op)
            diff.append({
                'entity': 'KukerRecipeLine',
                'op': 'add_line',
                'before': None,
                'after': {
                    'item_id': item.id,
                    'item_name': item.name,
                    'material_id': material.id,
                    'material_name': material.name,
                    'quantity': str(qty),
                    'unit': unit,
                    'fee': str(fee) if fee is not None else None,
                },
            })

        elif kind == 'update_line':
            line_id = _parse_int(raw_op.get('line_id'), f'operations[{idx}].line_id')
            line = (
                KukerRecipeLine.objects.select_related('item', 'material')
                .filter(pk=line_id, item__cafe=cafe)
                .first()
            )
            if line is None:
                raise ValueError(f'KukerRecipeLine #{line_id} was not found in cafe "{cafe.code}".')

            norm_op = {'op': 'update_line', 'line_id': line.id}
            new_qty = line.quantity
            new_unit = line.unit
            new_fee = line.fee

            has_change = False
            if 'quantity' in raw_op or 'qty' in raw_op:
                raw_qty = raw_op.get('quantity') if 'quantity' in raw_op else raw_op.get('qty')
                parsed_qty = _parse_decimal(
                    raw_qty,
                    f'operations[{idx}].quantity',
                    allow_none=False,
                    allow_zero=False,
                    allow_negative=False,
                )
                assert parsed_qty is not None
                new_qty = parsed_qty
                norm_op['quantity'] = str(new_qty)
                has_change = True

            if 'unit' in raw_op:
                new_unit = str(raw_op.get('unit') or '').strip()
                norm_op['unit'] = new_unit
                has_change = True

            if 'fee' in raw_op:
                new_fee = _parse_decimal(
                    raw_op.get('fee'),
                    f'operations[{idx}].fee',
                    allow_none=True,
                    allow_zero=True,
                    allow_negative=False,
                )
                norm_op['fee'] = str(new_fee) if new_fee is not None else None
                has_change = True

            if not has_change:
                raise ValueError(f'operations[{idx}] update_line must specify quantity, unit, or fee.')

            candidate = KukerRecipeLine(
                pk=line.pk,
                item=line.item,
                material=line.material,
                quantity=new_qty,
                unit=new_unit,
                fee=new_fee,
            )
            candidate._state.adding = False
            candidate.full_clean()

            normalized_ops.append(norm_op)
            diff.append({
                'entity': 'KukerRecipeLine',
                'op': 'update_line',
                'id': line.id,
                'before': _serialize_recipe_line(line),
                'after': _serialize_recipe_line(candidate),
            })

        elif kind == 'delete_line':
            line_id = _parse_int(raw_op.get('line_id'), f'operations[{idx}].line_id')
            line = (
                KukerRecipeLine.objects.select_related('item', 'material')
                .filter(pk=line_id, item__cafe=cafe)
                .first()
            )
            if line is None:
                raise ValueError(f'KukerRecipeLine #{line_id} was not found in cafe "{cafe.code}".')

            normalized_ops.append({'op': 'delete_line', 'line_id': line.id})
            diff.append({
                'entity': 'KukerRecipeLine',
                'op': 'delete_line',
                'id': line.id,
                'before': _serialize_recipe_line(line),
                'after': None,
            })

        elif kind == 'update_item':
            item_id = _parse_int(raw_op.get('item_id'), f'operations[{idx}].item_id')
            item = KukerItem.objects.select_related('product').filter(pk=item_id, cafe=cafe).first()
            if item is None:
                raise ValueError(f'KukerItem #{item_id} was not found in cafe "{cafe.code}".')

            raw_data = raw_op.get('data')
            if not isinstance(raw_data, dict) or not raw_data:
                raise ValueError(f'operations[{idx}].data must be a non-empty object.')

            unknown = sorted(set(raw_data.keys()) - RECIPE_ITEM_EDITABLE_FIELDS)
            if unknown:
                raise ValueError(f'Unsupported KukerItem field(s): {", ".join(unknown)}')

            cleaned: dict[str, Any] = {}
            if 'name' in raw_data:
                name = str(raw_data['name'] or '').strip()
                if not name:
                    raise ValueError('KukerItem name cannot be empty.')
                cleaned['name'] = name
            if 'category' in raw_data:
                cleaned['category'] = str(raw_data['category'] or '').strip()
            if 'group' in raw_data:
                cleaned['group'] = str(raw_data['group'] or '').strip()
            if 'out_qty' in raw_data:
                out_qty = _parse_decimal(
                    raw_data['out_qty'],
                    f'operations[{idx}].data.out_qty',
                    allow_none=True,
                    allow_zero=False,
                    allow_negative=False,
                )
                cleaned['out_qty'] = str(out_qty) if out_qty is not None else None
            if 'out_unit' in raw_data:
                cleaned['out_unit'] = str(raw_data['out_unit'] or '').strip()
            if 'price' in raw_data:
                price = _parse_decimal(
                    raw_data['price'],
                    f'operations[{idx}].data.price',
                    allow_none=True,
                    allow_zero=True,
                    allow_negative=False,
                )
                cleaned['price'] = str(price) if price is not None else None

            candidate = KukerItem(
                pk=item.pk,
                cafe=cafe,
                name=cleaned.get('name', item.name),
                key=unique_item_key(cafe, cleaned['name'], exclude_pk=item.pk)
                if 'name' in cleaned and cleaned['name'] != item.name
                else item.key,
                kind=item.kind,
                section_id=item.section_id,
                product_id=item.product_id,
                sheet=item.sheet,
                category=cleaned.get('category', item.category),
                group=cleaned.get('group', item.group),
                code=item.code,
                out_qty=Decimal(cleaned['out_qty'])
                if 'out_qty' in cleaned and cleaned['out_qty'] is not None
                else (None if 'out_qty' in cleaned else item.out_qty),
                out_unit=cleaned.get('out_unit', item.out_unit),
                price=Decimal(cleaned['price'])
                if 'price' in cleaned and cleaned['price'] is not None
                else (None if 'price' in cleaned else item.price),
                stated_total=item.stated_total,
                stated_fee=item.stated_fee,
                is_custom=item.is_custom,
            )
            candidate._state.adding = False
            candidate.full_clean()

            if item.kind == KukerItem.KIND_RAW and (
                'price' in cleaned or 'name' in cleaned or 'out_unit' in cleaned
            ):
                warnings.append(
                    f'تغییر ماده اولیه «{item.name}» از طریق sync_raw_material با کالای انبار مرتبط (Product) همگام‌سازی می‌شود.'
                )

            normalized_ops.append({'op': 'update_item', 'item_id': item.id, 'data': cleaned})
            diff.append({
                'entity': 'KukerItem',
                'op': 'update_item',
                'id': item.id,
                'before': _serialize_kuker_item(item),
                'after': _serialize_kuker_item(candidate),
            })

    payload = {'operations': normalized_ops}
    expected_hash = _recipe_changes_state_hash(payload, cafe)
    human_summary = f'پیشنهاد تغییر رسپی/اقلام منو ({len(normalized_ops)} عملیات) در کافه {cafe.name}'

    return create_pending_change(
        ctx,
        proposal_type='recipe_changes',
        cafe=cafe,
        reason=reason,
        human_summary=human_summary,
        payload=payload,
        diff=diff,
        warnings=warnings,
        record_count=len(normalized_ops),
        expected_state_hash=expected_hash,
        base_url=base_url,
    )


def register_product_tools() -> None:
    """Register Product and Recipe write-proposal MCP tools and safety handlers."""
    register_proposal_handler(
        'product_changes',
        _execute_product_changes,
        _product_changes_state_hash,
        requires_backup=False,
    )
    register_proposal_handler(
        'recipe_changes',
        _execute_recipe_changes,
        _recipe_changes_state_hash,
        requires_backup=False,
    )
    register_tool(
        McpToolSpec(
            name='propose_product_changes',
            description=(
                'Stage a domain-safe batch of Product create/update/deactivate proposals for out-of-band '
                'human approval. Automatically syncs inventory units and linked COGS raw materials on approval.'
            ),
            input_schema={
                'type': 'object',
                'properties': {
                    'cafe_code': {'type': 'string', 'description': 'Target cafe code.'},
                    'reason': {'type': 'string', 'description': 'Human-readable justification.'},
                    'operations': {
                        'type': 'array',
                        'items': {
                            'type': 'object',
                            'properties': {
                                'op': {'type': 'string', 'enum': ['create', 'update', 'deactivate']},
                                'id': {'type': 'integer'},
                                'data': {'type': 'object'},
                            },
                            'required': ['op'],
                        },
                    },
                },
                'required': ['cafe_code', 'operations', 'reason'],
            },
            handler=_propose_product_changes_handler,
            requires_write=True,
            annotations=dict(_WRITE_PROPOSAL_ANNOTATIONS),
        )
    )
    register_tool(
        McpToolSpec(
            name='propose_recipe_changes',
            description=(
                'Stage a domain-safe batch of COGS recipe line and KukerItem updates for out-of-band '
                'human approval. Automatically syncs raw material updates to linked Products on approval.'
            ),
            input_schema={
                'type': 'object',
                'properties': {
                    'cafe_code': {'type': 'string', 'description': 'Target cafe code.'},
                    'reason': {'type': 'string', 'description': 'Human-readable justification.'},
                    'operations': {
                        'type': 'array',
                        'items': {
                            'type': 'object',
                            'properties': {
                                'op': {
                                    'type': 'string',
                                    'enum': ['add_line', 'update_line', 'delete_line', 'update_item'],
                                },
                                'item_id': {'type': 'integer'},
                                'parent_id': {'type': 'integer'},
                                'material_id': {'type': 'integer'},
                                'line_id': {'type': 'integer'},
                                'quantity': {'type': ['string', 'number']},
                                'qty': {'type': ['string', 'number']},
                                'unit': {'type': 'string'},
                                'fee': {'type': ['string', 'number', 'null']},
                                'data': {'type': 'object'},
                            },
                            'required': ['op'],
                        },
                    },
                },
                'required': ['cafe_code', 'operations', 'reason'],
            },
            handler=_propose_recipe_changes_handler,
            requires_write=True,
            annotations=dict(_WRITE_PROPOSAL_ANNOTATIONS),
        )
    )
