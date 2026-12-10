"""Read-only MCP discovery, reference data, and ORM query tools."""
from __future__ import annotations

import uuid
from datetime import date, datetime, time as time_type
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.core.exceptions import FieldError
from django.db import models
from django.db.models import Q

from mcp_bridge.auth import McpAuthContext
from mcp_bridge.policy import (
    get_model_by_name,
    get_model_tier,
    is_sensitive_field,
    list_accessible_models,
    model_supports_deactivate,
    redact_record_dict,
    resolve_cafe_for_operation,
    scope_queryset_to_cafes,
)
from mcp_bridge.protocol import McpToolSpec, register_tool
from purchases.models import Cafe, Category, Department, Unit, Warehouse

_READ_ONLY_ANNOTATIONS = {'readOnlyHint': True, 'destructiveHint': False}

ALLOWED_FILTER_LOOKUPS = frozenset({
    'exact',
    'iexact',
    'contains',
    'icontains',
    'gt',
    'gte',
    'lt',
    'lte',
    'in',
    'isnull',
    'startswith',
    'endswith',
})


def _serialize_value(value: Any) -> Any:
    """Convert ORM values to JSON-safe primitives with recursive sensitive-key redaction."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date, time_type)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        try:
            return raw.decode('utf-8')
        except UnicodeDecodeError:
            return raw.hex()
    if isinstance(value, dict):
        return {
            str(k): _serialize_value(v)
            for k, v in value.items()
            if not is_sensitive_field(str(k))
        }
    if isinstance(value, (list, tuple)):
        return [_serialize_value(item) for item in value]
    return str(value)


def _parse_int_arg(value: Any, name: str, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError(f'Invalid integer value for {name}.')
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f'Invalid integer value for {name}.') from exc


def _list_models_handler(
    ctx: McpAuthContext,
    arguments: dict[str, Any],
    base_url: str,
) -> dict[str, Any]:
    cafe_code = arguments.get('cafe_code')
    if cafe_code is not None:
        cafe_code = str(cafe_code).strip() or None
    if cafe_code:
        resolve_cafe_for_operation(cafe_code, ctx.is_global, ctx.allowed_cafe_ids)

    items: list[dict[str, Any]] = []
    for model in list_accessible_models():
        try:
            scoped_qs = scope_queryset_to_cafes(
                model.objects.all(),
                ctx.is_global,
                ctx.allowed_cafe_ids,
                cafe_code=cafe_code,
            )
            count: int | None = scoped_qs.count()
        except PermissionError:
            count = None

        items.append({
            'model_name': model.__name__,
            'app_label': model._meta.app_label,
            'verbose_name': str(model._meta.verbose_name),
            'tier': get_model_tier(model),
            'supports_deactivate': model_supports_deactivate(model),
            'count': count,
        })

    return {'models': items}


def _describe_model_handler(
    ctx: McpAuthContext,
    arguments: dict[str, Any],
    base_url: str,
) -> dict[str, Any]:
    model_name = arguments.get('model_name')
    if not isinstance(model_name, str) or not model_name.strip():
        raise ValueError('model_name is required.')

    model = get_model_by_name(model_name)

    fields_info: list[dict[str, Any]] = []
    for field in model._meta.concrete_fields:
        if is_sensitive_field(field.name) or is_sensitive_field(field.attname):
            continue
        entry: dict[str, Any] = {
            'name': field.name,
            'attname': field.attname,
            'type': field.get_internal_type(),
            'verbose_name': str(getattr(field, 'verbose_name', field.name)),
            'null': bool(field.null),
            'blank': bool(field.blank),
            'primary_key': bool(field.primary_key),
            'unique': bool(field.unique),
            'editable': bool(field.editable),
        }
        max_length = getattr(field, 'max_length', None)
        if max_length is not None:
            entry['max_length'] = max_length
        if field.choices:
            entry['choices'] = [
                {'value': choice[0], 'label': str(choice[1])}
                for choice in field.choices
            ]
        if field.is_relation and field.related_model is not None:
            entry['related_model'] = field.related_model.__name__
        fields_info.append(entry)

    unique_together = [list(group) for group in model._meta.unique_together]

    return {
        'model_name': model.__name__,
        'app_label': model._meta.app_label,
        'db_table': model._meta.db_table,
        'verbose_name': str(model._meta.verbose_name),
        'tier': get_model_tier(model),
        'supports_deactivate': model_supports_deactivate(model),
        'fields': fields_info,
        'unique_together': unique_together,
    }


def _list_cafes_and_reference_data_handler(
    ctx: McpAuthContext,
    arguments: dict[str, Any],
    base_url: str,
) -> dict[str, Any]:
    cafe_code = arguments.get('cafe_code')
    if cafe_code is not None:
        cafe_code = str(cafe_code).strip() or None
    if cafe_code:
        resolve_cafe_for_operation(cafe_code, ctx.is_global, ctx.allowed_cafe_ids)

    cafes_qs = scope_queryset_to_cafes(
        Cafe.objects.filter(is_active=True),
        ctx.is_global,
        ctx.allowed_cafe_ids,
    ).order_by('code')

    warehouses_qs = scope_queryset_to_cafes(
        Warehouse.objects.select_related('cafe').all(),
        ctx.is_global,
        ctx.allowed_cafe_ids,
        cafe_code=cafe_code,
    ).order_by('cafe__code', 'name')

    departments_qs = scope_queryset_to_cafes(
        Department.objects.select_related('cafe').all(),
        ctx.is_global,
        ctx.allowed_cafe_ids,
        cafe_code=cafe_code,
    ).order_by('cafe__code', 'name')

    units_qs = scope_queryset_to_cafes(
        Unit.objects.select_related('cafe').all(),
        ctx.is_global,
        ctx.allowed_cafe_ids,
        cafe_code=cafe_code,
    ).order_by('cafe__code', 'name')

    categories_qs = scope_queryset_to_cafes(
        Category.objects.select_related('cafe').all(),
        ctx.is_global,
        ctx.allowed_cafe_ids,
        cafe_code=cafe_code,
    ).order_by('cafe__code', 'name')

    return {
        'cafes': [
            {
                'id': c.id,
                'name': c.name,
                'code': c.code,
                'is_active': c.is_active,
            }
            for c in cafes_qs
        ],
        'warehouses': [
            {
                'id': w.id,
                'name': w.name,
                'code': w.code,
                'cafe_code': w.cafe.code if w.cafe else None,
                'is_active': w.is_active,
            }
            for w in warehouses_qs
        ],
        'departments': [
            {
                'id': d.id,
                'name': d.name,
                'cafe_code': d.cafe.code if d.cafe else None,
                'is_active': d.is_active,
            }
            for d in departments_qs
        ],
        'units': [
            {
                'id': u.id,
                'name': u.name,
                'symbol': u.symbol,
                'cafe_code': u.cafe.code if u.cafe else None,
                'is_active': u.is_active,
            }
            for u in units_qs
        ],
        'categories': [
            {
                'id': cat.id,
                'name': cat.name,
                'parent_id': cat.parent_id,
                'cafe_code': cat.cafe.code if cat.cafe else None,
                'is_active': cat.is_active,
            }
            for cat in categories_qs
        ],
    }


def _build_allowed_field_map(
    model: type[models.Model],
) -> tuple[list[models.Field], dict[str, models.Field]]:
    concrete_safe: list[models.Field] = []
    by_key: dict[str, models.Field] = {}
    for field in model._meta.concrete_fields:
        if is_sensitive_field(field.name) or is_sensitive_field(field.attname):
            continue
        concrete_safe.append(field)
        by_key[field.name] = field
        by_key[field.attname] = field
    return concrete_safe, by_key


def _query_records_handler(
    ctx: McpAuthContext,
    arguments: dict[str, Any],
    base_url: str,
) -> dict[str, Any]:
    model_name = arguments.get('model_name')
    if not isinstance(model_name, str) or not model_name.strip():
        raise ValueError('model_name is required.')

    model = get_model_by_name(model_name)
    cafe_code = arguments.get('cafe_code')
    if cafe_code is not None:
        cafe_code = str(cafe_code).strip() or None

    concrete_safe, allowed_by_key = _build_allowed_field_map(model)

    qs = scope_queryset_to_cafes(
        model.objects.all(),
        ctx.is_global,
        ctx.allowed_cafe_ids,
        cafe_code=cafe_code,
    )

    filters = arguments.get('filters')
    if filters is not None:
        if not isinstance(filters, dict):
            raise ValueError('filters must be an object mapping field lookups to values.')
        for raw_key, value in filters.items():
            if not isinstance(raw_key, str) or not raw_key.strip():
                raise ValueError('Filter keys must be non-empty strings.')
            parts = raw_key.split('__')
            if len(parts) > 2:
                raise ValueError(f'Nested or invalid filter key is not allowed: {raw_key}')
            field_name = parts[0]
            lookup = parts[1] if len(parts) == 2 else 'exact'

            if is_sensitive_field(field_name):
                raise ValueError(f'Filtering on sensitive field is not allowed: {field_name}')
            if field_name not in allowed_by_key:
                raise ValueError(f'Unknown or disallowed filter field: {field_name}')
            if lookup not in ALLOWED_FILTER_LOOKUPS:
                raise ValueError(f'Unsupported filter lookup: {lookup}')
            if lookup == 'in' and not isinstance(value, (list, tuple)):
                raise ValueError(f'Filter "{raw_key}" requires a list value.')
            if lookup == 'isnull' and not isinstance(value, bool):
                raise ValueError(f'Filter "{raw_key}" requires a boolean value.')

            try:
                qs = qs.filter(**{f'{field_name}__{lookup}': value})
            except (ValueError, TypeError, FieldError) as exc:
                raise ValueError(f'Invalid filter "{raw_key}": {exc}') from exc

    search = arguments.get('search')
    if search is not None:
        if not isinstance(search, str):
            raise ValueError('search must be a string.')
        search_term = search.strip()
        if search_term:
            text_fields = [
                f for f in concrete_safe
                if isinstance(f, (models.CharField, models.TextField))
            ]
            if text_fields:
                search_q = Q()
                for tf in text_fields:
                    search_q |= Q(**{f'{tf.name}__icontains': search_term})
                qs = qs.filter(search_q)

    order_by = arguments.get('order_by')
    if order_by is not None:
        raw_orders = [order_by] if isinstance(order_by, str) else order_by
        if not isinstance(raw_orders, list) or not all(isinstance(o, str) for o in raw_orders):
            raise ValueError('order_by must be a string or list of strings.')
        validated_orders: list[str] = []
        for item in raw_orders:
            cleaned = item.strip()
            if not cleaned:
                continue
            desc = cleaned.startswith('-')
            field_name = cleaned[1:] if desc else cleaned
            if is_sensitive_field(field_name):
                raise ValueError(f'Ordering by sensitive field is not allowed: {field_name}')
            if field_name not in allowed_by_key:
                raise ValueError(f'Unknown or disallowed order_by field: {field_name}')
            validated_orders.append(f'-{field_name}' if desc else field_name)
        if validated_orders:
            qs = qs.order_by(*validated_orders)

    requested_fields = arguments.get('fields')
    selected_pairs: list[tuple[str, models.Field]]
    if requested_fields is not None:
        if not isinstance(requested_fields, list) or not all(
            isinstance(f, str) for f in requested_fields
        ):
            raise ValueError('fields must be a list of field names.')
        selected_pairs = []
        for fname in requested_fields:
            cleaned = fname.strip()
            if is_sensitive_field(cleaned):
                raise ValueError(f'Selecting sensitive field is not allowed: {cleaned}')
            if cleaned not in allowed_by_key:
                raise ValueError(f'Unknown or disallowed field: {cleaned}')
            selected_pairs.append((cleaned, allowed_by_key[cleaned]))
    else:
        selected_pairs = [(f.attname, f) for f in concrete_safe]

    max_rows = max(1, int(getattr(settings, 'MCP_SQL_MAX_ROWS', 200)))
    limit = _parse_int_arg(arguments.get('limit'), 'limit', 50)
    limit = max(1, min(limit, max_rows))

    offset = _parse_int_arg(arguments.get('offset'), 'offset', 0)
    if offset < 0:
        raise ValueError('offset must be >= 0.')

    total = qs.count()
    objs = list(qs[offset:offset + limit])

    records: list[dict[str, Any]] = []
    for obj in objs:
        raw_rec = {
            out_key: _serialize_value(getattr(obj, field.attname))
            for out_key, field in selected_pairs
        }
        records.append(redact_record_dict(raw_rec))

    return {
        'model_name': model.__name__,
        'total': total,
        'limit': limit,
        'offset': offset,
        'records': records,
    }


def register_discovery_tools() -> None:
    """Register read-only discovery, reference-data, and ORM query MCP tools."""
    register_tool(
        McpToolSpec(
            name='list_models',
            description='List accessible Syntel models with tier, deactivate support, and scoped record counts.',
            input_schema={
                'type': 'object',
                'properties': {
                    'cafe_code': {'type': 'string', 'description': 'Optional cafe code to scope counts.'},
                },
            },
            handler=_list_models_handler,
            requires_write=False,
            annotations=dict(_READ_ONLY_ANNOTATIONS),
        )
    )
    register_tool(
        McpToolSpec(
            name='describe_model',
            description='Inspect fields, relations, tier, and unique constraints for an accessible Syntel model.',
            input_schema={
                'type': 'object',
                'properties': {
                    'model_name': {'type': 'string', 'description': 'Model name (e.g. Product or purchases.Product).'},
                },
                'required': ['model_name'],
            },
            handler=_describe_model_handler,
            requires_write=False,
            annotations=dict(_READ_ONLY_ANNOTATIONS),
        )
    )
    register_tool(
        McpToolSpec(
            name='list_cafes_and_reference_data',
            description='List active cafes and scoped reference data (warehouses, departments, units, categories).',
            input_schema={
                'type': 'object',
                'properties': {
                    'cafe_code': {'type': 'string', 'description': 'Optional cafe code to filter reference data.'},
                },
            },
            handler=_list_cafes_and_reference_data_handler,
            requires_write=False,
            annotations=dict(_READ_ONLY_ANNOTATIONS),
        )
    )
    register_tool(
        McpToolSpec(
            name='query_records',
            description='Query records of an accessible Syntel model with safe filters, search, ordering, and pagination.',
            input_schema={
                'type': 'object',
                'properties': {
                    'model_name': {'type': 'string', 'description': 'Target model name.'},
                    'cafe_code': {'type': 'string', 'description': 'Optional cafe code filter.'},
                    'filters': {'type': 'object', 'description': 'Field or field__lookup filter mapping.'},
                    'search': {'type': 'string', 'description': 'Case-insensitive text search across text fields.'},
                    'order_by': {
                        'oneOf': [
                            {'type': 'string'},
                            {'type': 'array', 'items': {'type': 'string'}},
                        ],
                        'description': 'Field name(s) to order by (prefix with - for descending).',
                    },
                    'fields': {
                        'type': 'array',
                        'items': {'type': 'string'},
                        'description': 'Optional subset of fields to include in returned records.',
                    },
                    'limit': {'type': 'integer', 'default': 50, 'minimum': 1, 'maximum': 200},
                    'offset': {'type': 'integer', 'default': 0, 'minimum': 0},
                },
                'required': ['model_name'],
            },
            handler=_query_records_handler,
            requires_write=False,
            annotations=dict(_READ_ONLY_ANNOTATIONS),
        )
    )
