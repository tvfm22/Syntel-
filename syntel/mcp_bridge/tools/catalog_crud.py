"""Master catalog mutation write-proposal MCP tool (Tier-3 catalog models only)."""
from __future__ import annotations

from typing import Any

from django.conf import settings
from django.db import transaction

from mcp_bridge.auth import McpAuthContext
from mcp_bridge.policy import (
    TIER_3_CATALOG_MODELS,
    get_model_by_name,
    model_supports_deactivate,
    resolve_cafe_for_operation,
)
from mcp_bridge.protocol import McpToolSpec, register_tool
from mcp_bridge.safety import (
    compute_canonical_hash,
    create_pending_change,
    register_proposal_handler,
)
from mcp_bridge.tools.imports import (
    apply_payload_fields_to_instance,
    clone_model_instance,
    coerce_field_value,
    get_editable_fields_map,
    model_has_cafe_fk,
    model_has_created_by_fk,
    normalize_persian_text,
    parse_localized_decimal,
    serialize_field_value,
    serialize_model_instance,
)
from purchases.models import Cafe

_WRITE_PROPOSAL_ANNOTATIONS = {'readOnlyHint': False, 'destructiveHint': False}


def _parse_record_id(raw_id: Any, label: str) -> int:
    if raw_id is None or isinstance(raw_id, bool):
        raise ValueError(f'{label} is required and must be an integer.')
    dec = parse_localized_decimal(raw_id)
    if dec != dec.to_integral_value() or dec <= 0:
        raise ValueError(f'{label} must be a positive integer.')
    return int(dec)


def _catalog_mutation_state_hash(payload: dict[str, Any], cafe: Cafe | None) -> str:
    """Hash current DB state of targeted IDs (update/deactivate) and matching create keys."""
    model_name = str(payload.get('model_name') or '')
    action = str(payload.get('action') or '')
    model = get_model_by_name(model_name)
    operations = payload.get('operations') or []

    assert cafe is not None
    base_qs = model.objects.filter(cafe=cafe) if model_has_cafe_fk(model) else model.objects.all()

    target_ids: set[int] = set()
    create_names: set[str] = set()
    for op in operations:
        if not isinstance(op, dict):
            continue
        if action in ('update', 'deactivate') and isinstance(op.get('id'), int):
            target_ids.add(op['id'])
        elif action == 'create':
            data = op.get('data') or {}
            name_val = data.get('name') or data.get('bank_name')
            if isinstance(name_val, str) and name_val.strip():
                create_names.add(normalize_persian_text(name_val))

    targets_state: list[dict[str, Any]] = []
    if target_ids:
        for obj in base_qs.filter(pk__in=target_ids).order_by('id'):
            targets_state.append(serialize_model_instance(obj))

    existing_create_conflicts: list[dict[str, Any]] = []
    if create_names:
        key_field = (
            'name'
            if any(f.name == 'name' for f in model._meta.concrete_fields)
            else 'bank_name'
            if any(f.name == 'bank_name' for f in model._meta.concrete_fields)
            else None
        )
        if key_field is not None:
            for obj in base_qs.order_by('id'):
                val = getattr(obj, key_field, None)
                if val is not None and normalize_persian_text(str(val)) in create_names:
                    existing_create_conflicts.append({'id': obj.pk, key_field: str(val)})

    return compute_canonical_hash({
        'model_name': model.__name__,
        'action': action,
        'targets': targets_state,
        'existing_create_conflicts': existing_create_conflicts,
    })


def _execute_catalog_mutation(pending, approving_user) -> dict[str, Any]:
    """Execute an approved catalog_mutation proposal inside transaction.atomic()."""
    payload = pending.payload_json or {}
    cafe = pending.cafe
    model = get_model_by_name(str(payload.get('model_name') or ''))
    action = str(payload.get('action') or '')
    operations = payload.get('operations') or []

    created_ids: list[int] = []
    updated_ids: list[int] = []
    deactivated_ids: list[int] = []

    with transaction.atomic():
        for op in operations:
            if action == 'create':
                instance = model()
                if model_has_cafe_fk(model):
                    setattr(instance, 'cafe', cafe)
                if model_has_created_by_fk(model) and getattr(instance, 'created_by_id', None) is None:
                    setattr(instance, 'created_by', pending.proposed_by or approving_user)

                apply_payload_fields_to_instance(instance, op.get('data') or {})
                instance.full_clean()
                instance.save()
                created_ids.append(int(instance.pk))

            elif action == 'update':
                qs = model.objects.select_for_update(of=('self',))
                if model_has_cafe_fk(model):
                    qs = qs.filter(cafe=cafe)
                instance = qs.get(pk=op['id'])
                apply_payload_fields_to_instance(instance, op.get('data') or {})
                instance.full_clean()
                instance.save()
                updated_ids.append(int(instance.pk))

            elif action == 'deactivate':
                if not model_supports_deactivate(model):
                    raise ValueError(
                        f'مدل {model.__name__} از غیرفعال‌سازی (is_active) پشتیبانی نمی‌کند.'
                    )
                qs = model.objects.select_for_update(of=('self',))
                if model_has_cafe_fk(model):
                    qs = qs.filter(cafe=cafe)
                instance = qs.get(pk=op['id'])
                setattr(instance, 'is_active', False)
                instance.save(update_fields=['is_active'])
                deactivated_ids.append(int(instance.pk))

            else:
                raise ValueError(f'Unsupported catalog_mutation action: {action}')

    return {
        'model_name': model.__name__,
        'action': action,
        'created_ids': created_ids,
        'updated_ids': updated_ids,
        'deactivated_ids': deactivated_ids,
    }


def _propose_catalog_mutation_handler(
    ctx: McpAuthContext,
    arguments: dict[str, Any],
    base_url: str,
) -> dict[str, Any]:
    model_name = str(arguments.get('model_name') or '').strip()
    if not model_name:
        raise ValueError('model_name is required.')
    model = get_model_by_name(model_name)
    if model.__name__ not in TIER_3_CATALOG_MODELS:
        raise ValueError(
            f'مدل {model.__name__} برای ابزار catalog_mutation مجاز نیست. '
            f'فقط مدل‌های پایه (Tier-3 Catalog) مجاز هستند.'
        )

    cafe_code = arguments.get('cafe_code')
    cafe = resolve_cafe_for_operation(str(cafe_code or ''), ctx.is_global, ctx.allowed_cafe_ids)

    action = str(arguments.get('action') or '').strip()
    if action not in ('create', 'update', 'deactivate'):
        raise ValueError('action must be one of create, update, deactivate.')

    if action == 'deactivate' and not model_supports_deactivate(model):
        raise ValueError(
            f'مدل {model.__name__} فیلد is_active ندارد و از عملیات deactivate پشتیبانی نمی‌کند.'
        )

    reason = str(arguments.get('reason') or '').strip()
    if not reason:
        raise ValueError('reason is required.')

    records = arguments.get('records')
    if not isinstance(records, list) or not records:
        raise ValueError('records must be a non-empty list of objects.')

    max_batch = int(getattr(settings, 'MCP_MAX_BATCH_ROWS', 500))
    if len(records) > max_batch:
        raise ValueError(
            f'تعداد رکوردها ({len(records)}) از سقف مجاز ({max_batch}) بیشتر است.'
        )

    editable_fields = get_editable_fields_map(model)
    base_qs = model.objects.filter(cafe=cafe) if model_has_cafe_fk(model) else model.objects.all()

    operations: list[dict[str, Any]] = []
    diff: list[dict[str, Any]] = []
    warnings: list[str] = []
    seen_target_ids: set[int] = set()

    for idx, raw_rec in enumerate(records):
        if not isinstance(raw_rec, dict):
            raise ValueError(f'records[{idx}] must be an object.')

        if action == 'create':
            if not raw_rec:
                raise ValueError(f'records[{idx}] cannot be empty.')
            coerced_data: dict[str, Any] = {}
            for key, raw_val in raw_rec.items():
                field = editable_fields.get(key)
                if field is None:
                    raise ValueError(
                        f'فیلد نامعتبر یا غیرقابل ویرایش در records[{idx}] برای {model.__name__}: {key}'
                    )
                attname, coerced_val = coerce_field_value(
                    field,
                    raw_val,
                    cafe,
                    key_used=key,
                    normalize_text=True,
                )
                coerced_data[attname] = coerced_val

            # Dry-run validation on unsaved instance (never saves)
            candidate = model()
            if model_has_cafe_fk(model):
                setattr(candidate, 'cafe', cafe)
            if model_has_created_by_fk(model) and getattr(candidate, 'created_by_id', None) is None:
                setattr(candidate, 'created_by', ctx.user)
            for attname, val in coerced_data.items():
                setattr(candidate, attname, val)
            candidate.full_clean()

            serialized_data = {k: serialize_field_value(v) for k, v in coerced_data.items()}
            operations.append({'data': serialized_data})
            diff.append({
                'entity': model.__name__,
                'op': 'create',
                'before': None,
                'after': serialized_data,
            })

        elif action == 'update':
            rec_id = _parse_record_id(raw_rec.get('id'), f'records[{idx}].id')
            if rec_id in seen_target_ids:
                raise ValueError(f'Duplicate record id #{rec_id} in records batch.')
            existing = base_qs.filter(pk=rec_id).first()
            if existing is None:
                raise ValueError(
                    f'{model.__name__} #{rec_id} در کافه «{cafe.code}» یافت نشد.'
                )

            update_keys = {k: v for k, v in raw_rec.items() if k != 'id'}
            if not update_keys:
                raise ValueError(
                    f'records[{idx}] must include at least one field to update besides id.'
                )

            coerced_data = {}
            for key, raw_val in update_keys.items():
                field = editable_fields.get(key)
                if field is None:
                    raise ValueError(
                        f'فیلد نامعتبر یا غیرقابل ویرایش در records[{idx}] برای {model.__name__}: {key}'
                    )
                attname, coerced_val = coerce_field_value(
                    field,
                    raw_val,
                    cafe,
                    key_used=key,
                    normalize_text=True,
                )
                coerced_data[attname] = coerced_val

            # Dry-run validation on cloned in-memory instance (never saves)
            candidate = clone_model_instance(existing)
            for attname, val in coerced_data.items():
                setattr(candidate, attname, val)
            candidate.full_clean()

            serialized_data = {k: serialize_field_value(v) for k, v in coerced_data.items()}
            before_snap = {
                k: serialize_field_value(getattr(existing, k)) for k in coerced_data
            }

            seen_target_ids.add(rec_id)
            operations.append({'id': rec_id, 'data': serialized_data})
            diff.append({
                'entity': model.__name__,
                'op': 'update',
                'id': rec_id,
                'before': before_snap,
                'after': serialized_data,
            })

        elif action == 'deactivate':
            rec_id = _parse_record_id(raw_rec.get('id'), f'records[{idx}].id')
            if rec_id in seen_target_ids:
                raise ValueError(f'Duplicate record id #{rec_id} in records batch.')
            existing = base_qs.filter(pk=rec_id).first()
            if existing is None:
                raise ValueError(
                    f'{model.__name__} #{rec_id} در کافه «{cafe.code}» یافت نشد.'
                )

            seen_target_ids.add(rec_id)
            operations.append({'id': rec_id})
            diff.append({
                'entity': model.__name__,
                'op': 'deactivate',
                'id': rec_id,
                'before': {'is_active': getattr(existing, 'is_active', True)},
                'after': {'is_active': False},
            })

    payload = {
        'model_name': model.__name__,
        'action': action,
        'operations': operations,
    }
    expected_hash = _catalog_mutation_state_hash(payload, cafe)
    human_summary = (
        f'پیشنهاد {action} روی {model.__name__} ({len(operations)} رکورد) در کافه {cafe.name}'
    )

    return create_pending_change(
        ctx,
        proposal_type='catalog_mutation',
        cafe=cafe,
        reason=reason,
        human_summary=human_summary,
        payload=payload,
        diff=diff,
        warnings=warnings,
        record_count=len(operations),
        expected_state_hash=expected_hash,
        base_url=base_url,
    )


def register_catalog_tools() -> None:
    """Register catalog_mutation safety handler and propose_catalog_mutation MCP tool (idempotent)."""
    register_proposal_handler(
        'catalog_mutation',
        _execute_catalog_mutation,
        _catalog_mutation_state_hash,
        requires_backup=False,
    )

    register_tool(
        McpToolSpec(
            name='propose_catalog_mutation',
            description=(
                'Validate and stage create, update, or deactivate mutations for Tier-3 master '
                'catalog models (Category, Unit, Supplier, Department, Warehouse, PaymentLocation, '
                'PaymentType, PaymentAccount, MenuSection, AssetCategory, AssetCatalog). '
                'Never mutates the database directly; requires out-of-band human approval.'
            ),
            input_schema={
                'type': 'object',
                'properties': {
                    'model_name': {
                        'type': 'string',
                        'description': 'Tier-3 catalog model name.',
                    },
                    'cafe_code': {'type': 'string', 'description': 'Active cafe code.'},
                    'action': {
                        'type': 'string',
                        'enum': ['create', 'update', 'deactivate'],
                    },
                    'records': {
                        'type': 'array',
                        'items': {'type': 'object'},
                        'description': 'List of record payloads (must include id for update/deactivate).',
                    },
                    'reason': {'type': 'string', 'description': 'Business justification.'},
                },
                'required': ['model_name', 'cafe_code', 'action', 'records', 'reason'],
                'additionalProperties': False,
            },
            handler=_propose_catalog_mutation_handler,
            requires_write=True,
            annotations=dict(_WRITE_PROPOSAL_ANNOTATIONS),
        )
    )
