"""Excel/CSV import write-proposal MCP tool with Persian/Arabic normalization."""
from __future__ import annotations

import base64
import binascii
import csv
import io
import re
from decimal import Decimal, InvalidOperation
from typing import Any

import openpyxl
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.db.models import Q

from mcp_bridge.auth import McpAuthContext
from mcp_bridge.policy import (
    TIER_3_CATALOG_MODELS,
    TIER_3_PRODUCT_RECIPE_MODELS,
    get_model_by_name,
    resolve_cafe_for_operation,
)
from mcp_bridge.protocol import McpToolSpec, register_tool
from mcp_bridge.safety import (
    compute_canonical_hash,
    create_pending_change,
    register_proposal_handler,
)
from purchases.models import Cafe, Category, KukerItem, Product, Unit
from purchases.services.inventory import sync_product_unit_on_inventory
from purchases.services.product_sync import sync_product, sync_raw_material, unique_item_key

MAX_IMPORT_FILE_BYTES = 5 * 1024 * 1024  # 5 MB

_ALLOWED_IMPORT_MODELS = TIER_3_CATALOG_MODELS | TIER_3_PRODUCT_RECIPE_MODELS
_WRITE_PROPOSAL_ANNOTATIONS = {'readOnlyHint': False, 'destructiveHint': False}

_PERSIAN_CHAR_MAP = str.maketrans({
    '\u064a': '\u06cc',  # Arabic Yeh ي -> Persian Yeh ی
    '\u0649': '\u06cc',  # Alef Maksura ى -> Persian Yeh ی
    '\u0643': '\u06a9',  # Arabic Kaf ك -> Persian Kaf ک
    '\u0629': '\u0647',  # Teh Marbuta ة -> Heh ه
    '\u06f0': '0',
    '\u06f1': '1',
    '\u06f2': '2',
    '\u06f3': '3',
    '\u06f4': '4',
    '\u06f5': '5',
    '\u06f6': '6',
    '\u06f7': '7',
    '\u06f8': '8',
    '\u06f9': '9',
    '\u0660': '0',
    '\u0661': '1',
    '\u0662': '2',
    '\u0663': '3',
    '\u0664': '4',
    '\u0665': '5',
    '\u0666': '6',
    '\u0667': '7',
    '\u0668': '8',
    '\u0669': '9',
})

_EDGE_STRIP_CHARS = ' \t\r\n\u200b\u200c\u200d\u200e\u200f\ufeff'
_WHITESPACE_RE = re.compile(r'\s+')
_THOUSANDS_AND_SPACE_RE = re.compile(r'[,،٬_\s\u00a0\u200c]+')

_SYSTEM_READONLY_FIELDS = frozenset({
    'id',
    'pk',
    'cafe',
    'cafe_id',
    'created_at',
    'updated_at',
    'created_by',
    'created_by_id',
})

_GLOBAL_FALLBACK_FK_MODELS = frozenset({'Category', 'Unit'})

_TRUE_STRINGS = frozenset({'true', '1', 'yes', 'y', 'on', 'بله', 'فعال'})
_FALSE_STRINGS = frozenset({'false', '0', 'no', 'n', 'off', 'خیر', 'غیرفعال', 'خير', 'غيرفعال'})


def normalize_persian_text(value: str) -> str:
    """Normalize Arabic/Persian characters, digits, zero-width edges, and whitespace."""
    if value is None:
        return ''
    text = str(value).translate(_PERSIAN_CHAR_MAP)
    text = text.strip(_EDGE_STRIP_CHARS)
    text = _WHITESPACE_RE.sub(' ', text)
    return text.strip(_EDGE_STRIP_CHARS)


def parse_localized_decimal(value: Any) -> Decimal:
    """Parse a number with Persian/Arabic digits and localized thousands separators into a finite Decimal."""
    if value is None or isinstance(value, bool):
        raise ValueError(f'مقدار عددی نامعتبر است: {value!r}')
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f'مقدار عددی نامعتبر است: {value!r}')
        return value
    if isinstance(value, (int, float)):
        try:
            dec = Decimal(str(value))
        except (InvalidOperation, ValueError) as exc:
            raise ValueError(f'مقدار عددی نامعتبر است: {value!r}') from exc
        if not dec.is_finite():
            raise ValueError(f'مقدار عددی نامعتبر است: {value!r}')
        return dec

    normalized = normalize_persian_text(str(value))
    normalized = normalized.replace('\u066b', '.')  # Arabic decimal separator ٫
    cleaned = _THOUSANDS_AND_SPACE_RE.sub('', normalized)
    if not cleaned:
        raise ValueError(f'مقدار عددی خالی یا نامعتبر است: {value!r}')
    try:
        dec = Decimal(cleaned)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f'مقدار عددی نامعتبر است: {value!r}') from exc
    if not dec.is_finite():
        raise ValueError(f'مقدار عددی نامعتبر است: {value!r}')
    return dec


def parse_excel_or_csv_base64(file_base64: str, file_format: str) -> list[dict[str, Any]]:
    """Decode a Base64 .xlsx or .csv payload (<= 5 MB) into a list of row dicts."""
    if not isinstance(file_base64, str) or not file_base64.strip():
        raise ValueError('file_base64 must be a non-empty Base64 string.')

    fmt = str(file_format or '').strip().lower().lstrip('.')
    if fmt not in ('xlsx', 'csv'):
        raise ValueError(f'Unsupported file_format: {file_format!r}. Expected "xlsx" or "csv".')

    compact_b64 = re.sub(r'\s+', '', file_base64)
    # Fast pre-check before allocating decoded bytes
    max_b64_len = ((MAX_IMPORT_FILE_BYTES + 2) // 3) * 4 + 4
    if len(compact_b64) > max_b64_len:
        raise ValueError(
            f'حجم فایل ارسالی از سقف مجاز ({MAX_IMPORT_FILE_BYTES // (1024 * 1024)} مگابایت) بیشتر است.'
        )

    try:
        raw = base64.b64decode(compact_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError('محتوای Base64 نامعتبر است.') from exc

    if len(raw) > MAX_IMPORT_FILE_BYTES:
        raise ValueError(
            f'حجم فایل ارسالی ({len(raw)} بایت) از سقف مجاز ({MAX_IMPORT_FILE_BYTES} بایت) بیشتر است.'
        )

    if fmt == 'xlsx':
        try:
            wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        except Exception as exc:
            raise ValueError(f'خطا در خواندن فایل اکسل (.xlsx): {exc}') from exc
        try:
            ws = wb.active
            if ws is None:
                return []
            rows_iter = ws.iter_rows(values_only=True)
            header_row = next(rows_iter, None)
            if not header_row:
                return []
            headers = [
                str(cell).strip() if cell is not None else ''
                for cell in header_row
            ]
            parsed_rows: list[dict[str, Any]] = []
            for values in rows_iter:
                if values is None:
                    continue
                if all(v is None or (isinstance(v, str) and not v.strip()) for v in values):
                    continue
                row_dict: dict[str, Any] = {}
                for idx, header in enumerate(headers):
                    if not header:
                        continue
                    row_dict[header] = values[idx] if idx < len(values) else None
                parsed_rows.append(row_dict)
            return parsed_rows
        finally:
            wb.close()

    # CSV (UTF-8 with optional BOM)
    try:
        text = raw.decode('utf-8-sig')
    except UnicodeDecodeError as exc:
        raise ValueError('فایل CSV باید با کدگذاری UTF-8 باشد.') from exc

    reader = csv.DictReader(io.StringIO(text))
    parsed_csv: list[dict[str, Any]] = []
    for row in reader:
        if not row:
            continue
        cleaned_row = {
            str(k).strip(): v
            for k, v in row.items()
            if k is not None and str(k).strip()
        }
        if all(v is None or (isinstance(v, str) and not v.strip()) for v in cleaned_row.values()):
            continue
        parsed_csv.append(cleaned_row)
    return parsed_csv


# ---------------------------------------------------------------------------
# Shared model introspection, FK resolution, coercion, cloning, serialization
# ---------------------------------------------------------------------------


def model_has_cafe_fk(model: type[models.Model]) -> bool:
    return any(f.name == 'cafe' and f.related_model is Cafe for f in model._meta.concrete_fields)


def model_has_created_by_fk(model: type[models.Model]) -> bool:
    return any(f.name == 'created_by' and f.is_relation for f in model._meta.concrete_fields)


def get_editable_fields_map(model: type[models.Model]) -> dict[str, models.Field]:
    """Return mapping of accepted field keys (field.name and fk.attname) to concrete Field."""
    mapping: dict[str, models.Field] = {}
    for field in model._meta.concrete_fields:
        if not field.editable:
            continue
        if field.name in _SYSTEM_READONLY_FIELDS or field.attname in _SYSTEM_READONLY_FIELDS:
            continue
        if isinstance(field, (models.FileField, models.ImageField)):
            continue
        mapping[field.name] = field
        if field.is_relation and field.attname != field.name:
            mapping[field.attname] = field
    return mapping


def clone_model_instance(obj: models.Model) -> models.Model:
    """Clone an existing model instance into an unsaved in-memory object with the same PK."""
    model = obj.__class__
    kwargs = {field.attname: getattr(obj, field.attname) for field in model._meta.concrete_fields}
    clone = model(**kwargs)
    clone._state.adding = False
    clone._state.db = obj._state.db
    return clone


def serialize_model_instance(obj: models.Model) -> dict[str, Any]:
    """Deterministically serialize concrete fields of a model instance for diffs/hashes."""
    out: dict[str, Any] = {}
    for field in obj._meta.concrete_fields:
        if isinstance(field, (models.FileField, models.ImageField)):
            val = getattr(obj, field.name)
            out[field.attname] = val.name if val else ''
            continue
        val = getattr(obj, field.attname)
        if isinstance(val, Decimal):
            out[field.attname] = str(val)
        elif hasattr(val, 'isoformat'):
            out[field.attname] = val.isoformat()
        else:
            out[field.attname] = val
    return out


def serialize_field_value(value: Any) -> Any:
    """Convert a coerced Python field value into a JSON-safe representation."""
    if isinstance(value, Decimal):
        return str(value)
    if hasattr(value, 'isoformat'):
        return value.isoformat()
    return value


def _scope_model_qs_to_cafe(model: type[models.Model], cafe: Cafe) -> models.QuerySet:
    if model_has_cafe_fk(model):
        return model.objects.filter(cafe=cafe)
    if model.__name__ == 'KukerRecipeLine':
        return model.objects.filter(item__cafe=cafe)
    raise ValueError(f'Model {model.__name__} has no direct cafe scoping path.')


def _related_queryset_for_cafe(rel_model: type[models.Model], cafe: Cafe) -> models.QuerySet:
    if rel_model.__name__ in _GLOBAL_FALLBACK_FK_MODELS:
        return rel_model.objects.filter(Q(cafe=cafe) | Q(cafe__isnull=True))
    if model_has_cafe_fk(rel_model):
        return rel_model.objects.filter(cafe=cafe)
    raise ValueError(f'Related model {rel_model.__name__} cannot be scoped to cafe.')


def resolve_fk_value(
    field: models.Field,
    raw_value: Any,
    cafe: Cafe,
    *,
    force_id: bool = False,
) -> int | None:
    """Resolve an FK field value by ID or normalized Persian name within cafe (plus global Category/Unit)."""
    if raw_value is None or (isinstance(raw_value, str) and not raw_value.strip()):
        if field.null:
            return None
        raise ValueError(f'فیلد {field.name} الزامی است.')

    rel_model = field.related_model
    assert rel_model is not None
    qs = _related_queryset_for_cafe(rel_model, cafe)

    # Check if raw_value should be treated as an integer PK
    as_int: int | None = None
    if isinstance(raw_value, bool):
        raise ValueError(f'مقدار نامعتبر برای فیلد {field.name}: {raw_value!r}')
    if isinstance(raw_value, int):
        as_int = raw_value
    elif isinstance(raw_value, str):
        norm_str = normalize_persian_text(raw_value)
        if norm_str.isdigit():
            as_int = int(norm_str)

    if force_id or as_int is not None:
        if as_int is None:
            raise ValueError(f'شناسه عددی نامعتبر برای {field.attname}: {raw_value!r}')
        if not qs.filter(pk=as_int).exists():
            raise ValueError(
                f'{rel_model.__name__} با شناسه #{as_int} در کافه «{cafe.code}» یافت نشد.'
            )
        return as_int

    target_norm = normalize_persian_text(str(raw_value))
    if not target_norm:
        if field.null:
            return None
        raise ValueError(f'فیلد {field.name} الزامی است.')

    has_name = any(f.name == 'name' for f in rel_model._meta.concrete_fields)
    has_code = any(f.name == 'code' for f in rel_model._meta.concrete_fields)
    has_key = any(f.name == 'key' for f in rel_model._meta.concrete_fields)

    cafe_match: models.Model | None = None
    global_match: models.Model | None = None

    for candidate in qs.order_by('id'):
        matched = False
        if has_name and normalize_persian_text(getattr(candidate, 'name', '') or '') == target_norm:
            matched = True
        elif has_code and normalize_persian_text(getattr(candidate, 'code', '') or '') == target_norm:
            matched = True
        elif has_key and normalize_persian_text(getattr(candidate, 'key', '') or '') == target_norm:
            matched = True

        if matched:
            if getattr(candidate, 'cafe_id', None) == cafe.id:
                cafe_match = candidate
                break
            if global_match is None:
                global_match = candidate

    found = cafe_match or global_match
    if found is None:
        raise ValueError(
            f'{rel_model.__name__} با عنوان «{raw_value}» در کافه «{cafe.code}» یافت نشد.'
        )
    return int(found.pk)


def coerce_field_value(
    field: models.Field,
    raw_value: Any,
    cafe: Cafe,
    *,
    key_used: str = '',
    normalize_text: bool = True,
) -> tuple[str, Any]:
    """Coerce a raw input value for a concrete Django field, returning (attname, coerced_value)."""
    if field.is_relation:
        force_id = key_used == field.attname and field.attname != field.name
        pk_val = resolve_fk_value(field, raw_value, cafe, force_id=force_id)
        return field.attname, pk_val

    if isinstance(field, models.BooleanField):
        if raw_value is None or (isinstance(raw_value, str) and not raw_value.strip()):
            if field.null:
                return field.attname, None
            raise ValueError(f'مقدار بولی نامعتبر برای {field.name}.')
        if isinstance(raw_value, bool):
            return field.attname, raw_value
        if isinstance(raw_value, (int, float)) and raw_value in (0, 1):
            return field.attname, bool(raw_value)
        norm = normalize_persian_text(str(raw_value)).lower()
        if norm in _TRUE_STRINGS:
            return field.attname, True
        if norm in _FALSE_STRINGS:
            return field.attname, False
        raise ValueError(f'مقدار بولی نامعتبر برای {field.name}: {raw_value!r}')

    if isinstance(field, models.DecimalField):
        if raw_value is None or (isinstance(raw_value, str) and not raw_value.strip()):
            if field.null:
                return field.attname, None
            raise ValueError(f'فیلد {field.name} الزامی است.')
        return field.attname, parse_localized_decimal(raw_value)

    if isinstance(
        field,
        (
            models.IntegerField,
            models.PositiveIntegerField,
            models.SmallIntegerField,
            models.PositiveSmallIntegerField,
            models.BigIntegerField,
        ),
    ):
        if raw_value is None or (isinstance(raw_value, str) and not raw_value.strip()):
            if field.null:
                return field.attname, None
            raise ValueError(f'فیلد {field.name} الزامی است.')
        dec = parse_localized_decimal(raw_value)
        if dec != dec.to_integral_value():
            raise ValueError(f'فیلد {field.name} باید عدد صحیح باشد: {raw_value!r}')
        return field.attname, int(dec)

    if isinstance(field, (models.CharField, models.TextField)):
        if raw_value is None:
            return field.attname, None if field.null else ''
        text = str(raw_value)
        if normalize_text:
            text = normalize_persian_text(text)
        else:
            text = text.strip()
        return field.attname, text

    return field.attname, raw_value


def apply_payload_fields_to_instance(instance: models.Model, data: dict[str, Any]) -> None:
    """Apply JSON-serialized field values onto a model instance with proper Decimal conversion."""
    fields_by_attname = {f.attname: f for f in instance._meta.concrete_fields}
    for attname, val in data.items():
        field = fields_by_attname.get(attname)
        if field is not None and isinstance(field, models.DecimalField) and val is not None:
            setattr(instance, attname, Decimal(str(val)))
        else:
            setattr(instance, attname, val)


def _format_validation_error(exc: ValidationError) -> str:
    if hasattr(exc, 'message_dict'):
        parts = [f'{k}: {", ".join(v)}' for k, v in exc.message_dict.items()]
        return '; '.join(parts)
    return '; '.join(exc.messages)


def _values_equal(field: models.Field, old_val: Any, new_val: Any) -> bool:
    if old_val is None and new_val is None:
        return True
    if old_val is None or new_val is None:
        return False
    if isinstance(field, models.DecimalField):
        try:
            return Decimal(str(old_val)) == Decimal(str(new_val))
        except (InvalidOperation, ValueError):
            return old_val == new_val
    return old_val == new_val


# ---------------------------------------------------------------------------
# Excel/CSV import state hash & executor
# ---------------------------------------------------------------------------


def _excel_import_state_hash(payload: dict[str, Any], cafe: Cafe | None) -> str:
    """Hash current DB state of all update targets and any existing records matching create keys."""
    model_name = str(payload.get('target_model') or '')
    match_by = str(payload.get('match_by') or 'name')
    model = get_model_by_name(model_name)
    operations = payload.get('operations') or []

    update_ids: set[int] = set()
    create_match_values: set[str] = set()
    for op in operations:
        if not isinstance(op, dict):
            continue
        if op.get('op') == 'update' and isinstance(op.get('id'), int):
            update_ids.add(op['id'])
        elif op.get('op') == 'create':
            data = op.get('data') or {}
            if match_by in data and data[match_by] is not None:
                create_match_values.add(normalize_persian_text(str(data[match_by])))

    assert cafe is not None
    base_qs = _scope_model_qs_to_cafe(model, cafe)

    updated_targets_state: list[dict[str, Any]] = []
    if update_ids:
        for obj in base_qs.filter(pk__in=update_ids).order_by('id'):
            updated_targets_state.append(serialize_model_instance(obj))

    existing_create_conflicts: list[dict[str, Any]] = []
    if create_match_values and match_by != 'id' and any(
        f.name == match_by for f in model._meta.concrete_fields
    ):
        for obj in base_qs.order_by('id'):
            val = getattr(obj, match_by, None)
            if val is not None and normalize_persian_text(str(val)) in create_match_values:
                existing_create_conflicts.append({
                    'id': obj.pk,
                    match_by: str(val),
                })

    return compute_canonical_hash({
        'target_model': model.__name__,
        'match_by': match_by,
        'targets': updated_targets_state,
        'existing_create_conflicts': existing_create_conflicts,
    })


def _execute_excel_import(pending, approving_user) -> dict[str, Any]:
    """Execute an approved excel_import proposal inside transaction.atomic()."""
    payload = pending.payload_json or {}
    cafe = pending.cafe
    model = get_model_by_name(str(payload.get('target_model') or ''))
    operations = payload.get('operations') or []

    created_ids: list[int] = []
    updated_ids: list[int] = []
    unit_sync_counts: dict[str, Any] = {}
    cogs_synced_ids: list[int] = []

    with transaction.atomic():
        for op in operations:
            kind = op['op']
            data = op.get('data') or {}

            if kind == 'create':
                instance = model()
                if model_has_cafe_fk(model):
                    setattr(instance, 'cafe', cafe)
                if model_has_created_by_fk(model) and getattr(instance, 'created_by_id', None) is None:
                    setattr(instance, 'created_by', pending.proposed_by or approving_user)

                apply_payload_fields_to_instance(instance, data)

                if model is KukerItem and not getattr(instance, 'key', ''):
                    instance.key = unique_item_key(cafe, instance.name)

                instance.full_clean()
                instance.save()
                created_ids.append(int(instance.pk))

                if model is Product and instance.base_unit_price is not None:
                    if sync_product(instance) is not None:
                        cogs_synced_ids.append(int(instance.pk))
                elif model is KukerItem and instance.kind == KukerItem.KIND_RAW:
                    _, synced_prod = sync_raw_material(instance, save=True)
                    if synced_prod is not None:
                        cogs_synced_ids.append(int(synced_prod.pk))

            elif kind == 'update':
                base_qs = _scope_model_qs_to_cafe(model, cafe)
                if model is Product:
                    instance = (
                        base_qs.select_for_update(of=('self',))
                        .select_related('unit')
                        .get(pk=op['id'])
                    )
                    old_unit = instance.unit
                    old_unit_id = instance.unit_id
                    old_name = instance.name
                    old_price = instance.base_unit_price

                    apply_payload_fields_to_instance(instance, data)
                    instance.full_clean()
                    instance.save()
                    updated_ids.append(int(instance.pk))

                    if instance.unit_id != old_unit_id and instance.unit_id is not None:
                        new_unit = Unit.objects.get(pk=instance.unit_id)
                        unit_sync_counts[str(instance.pk)] = sync_product_unit_on_inventory(
                            instance,
                            old_unit=old_unit,
                            new_unit=new_unit,
                        )

                    has_linked = KukerItem.objects.filter(cafe=cafe, product=instance).exists()
                    if (
                        instance.base_unit_price != old_price
                        or instance.name != old_name
                        or (has_linked and (instance.unit_id != old_unit_id or 'smallest_unit' in data))
                    ):
                        if sync_product(instance) is not None:
                            cogs_synced_ids.append(int(instance.pk))

                elif model is KukerItem:
                    instance = (
                        base_qs.select_for_update(of=('self',))
                        .select_related('product')
                        .get(pk=op['id'])
                    )
                    old_name = instance.name
                    old_price = instance.price
                    old_out_unit = instance.out_unit

                    apply_payload_fields_to_instance(instance, data)
                    if instance.name != old_name and 'key' not in data:
                        instance.key = unique_item_key(cafe, instance.name, exclude_pk=instance.pk)
                    instance.full_clean()
                    instance.save()
                    updated_ids.append(int(instance.pk))

                    if instance.kind == KukerItem.KIND_RAW and (
                        instance.price != old_price
                        or instance.name != old_name
                        or instance.out_unit != old_out_unit
                    ):
                        _, synced_prod = sync_raw_material(instance, save=True)
                        if synced_prod is not None:
                            cogs_synced_ids.append(int(synced_prod.pk))

                else:
                    instance = base_qs.select_for_update(of=('self',)).get(pk=op['id'])
                    apply_payload_fields_to_instance(instance, data)
                    instance.full_clean()
                    instance.save()
                    updated_ids.append(int(instance.pk))

            else:
                raise ValueError(f'Unsupported import operation: {kind}')

    return {
        'target_model': model.__name__,
        'created_ids': created_ids,
        'updated_ids': updated_ids,
        'unit_sync_counts': unit_sync_counts,
        'cogs_synced_ids': cogs_synced_ids,
    }


# ---------------------------------------------------------------------------
# Tool #10: propose_excel_import
# ---------------------------------------------------------------------------


def _build_column_mapper(
    column_mapping: dict[str, Any] | None,
    editable_fields: dict[str, models.Field],
) -> tuple[dict[str, str], dict[str, str]]:
    """Build exact and normalized Persian column-mapping lookup dicts."""
    exact_map: dict[str, str] = {}
    norm_map: dict[str, str] = {}

    if column_mapping:
        if not isinstance(column_mapping, dict):
            raise ValueError('column_mapping must be an object mapping header names to model fields.')
        for raw_header, target_field in column_mapping.items():
            header_str = str(raw_header).strip()
            target_str = str(target_field or '').strip()
            if not header_str or not target_str:
                continue
            exact_map[header_str] = target_str
            norm_map[normalize_persian_text(header_str).lower()] = target_str

    # Also allow direct model field names (case-insensitive / normalized)
    for field_key in editable_fields:
        norm_map.setdefault(field_key.lower(), field_key)
    norm_map.setdefault('id', 'id')

    return exact_map, norm_map


def _propose_excel_import_handler(
    ctx: McpAuthContext,
    arguments: dict[str, Any],
    base_url: str,
) -> dict[str, Any]:
    cafe_code = arguments.get('cafe_code')
    cafe = resolve_cafe_for_operation(str(cafe_code or ''), ctx.is_global, ctx.allowed_cafe_ids)

    target_model_name = str(arguments.get('target_model') or '').strip()
    if not target_model_name:
        raise ValueError('target_model is required.')
    model = get_model_by_name(target_model_name)
    if model.__name__ not in _ALLOWED_IMPORT_MODELS:
        raise ValueError(
            f'مدل {model.__name__} برای ورود گروهی (excel_import) مجاز نیست.'
        )

    reason = str(arguments.get('reason') or '').strip()
    if not reason:
        raise ValueError('reason is required.')

    mode = str(arguments.get('mode') or 'upsert').strip()
    if mode not in ('create_only', 'update_only', 'upsert'):
        raise ValueError('mode must be one of create_only, update_only, upsert.')

    match_by = str(arguments.get('match_by') or 'name').strip()
    concrete_field_names = {f.name for f in model._meta.concrete_fields}
    if match_by != 'id' and match_by not in concrete_field_names:
        raise ValueError(f'Field "{match_by}" does not exist on model {model.__name__}.')

    has_rows = arguments.get('rows') is not None
    has_file = arguments.get('file_base64') is not None
    if has_rows == has_file:
        raise ValueError('Provide either "rows" OR ("file_base64" + "file_format"), not both.')

    if has_rows:
        raw_rows = arguments['rows']
        if not isinstance(raw_rows, list):
            raise ValueError('rows must be a list of objects.')
        parsed_rows = raw_rows
    else:
        file_format = arguments.get('file_format')
        if not file_format:
            raise ValueError('file_format is required when file_base64 is provided.')
        parsed_rows = parse_excel_or_csv_base64(arguments['file_base64'], str(file_format))

    editable_fields = get_editable_fields_map(model)
    column_mapping = arguments.get('column_mapping')
    exact_map, norm_map = _build_column_mapper(column_mapping, editable_fields)

    # Index existing cafe-scoped records by match_by
    base_qs = _scope_model_qs_to_cafe(model, cafe)
    existing_by_id: dict[int, models.Model] = {}
    existing_by_key: dict[str, models.Model] = {}
    for obj in base_qs.order_by('id'):
        existing_by_id[int(obj.pk)] = obj
        if match_by != 'id':
            raw_key = getattr(obj, match_by, None)
            if raw_key is not None:
                norm_key = normalize_persian_text(str(raw_key))
                if norm_key and norm_key not in existing_by_key:
                    existing_by_key[norm_key] = obj

    planned_ops: list[dict[str, Any]] = []
    diff: list[dict[str, Any]] = []
    warnings: list[str] = []
    row_errors: list[dict[str, Any]] = []

    to_create = 0
    to_update = 0
    unchanged = 0
    seen_create_keys: set[str] = set()
    seen_update_ids: set[int] = set()

    for idx, raw_row in enumerate(parsed_rows, start=1):
        if not isinstance(raw_row, dict):
            row_errors.append({'row_index': idx, 'error': 'ردیف باید یک شیء JSON باشد.'})
            continue

        try:
            # Map column headers -> model field names
            mapped_row: dict[str, Any] = {}
            for raw_col, val in raw_row.items():
                col_str = str(raw_col).strip()
                if not col_str:
                    continue
                target_col = exact_map.get(col_str) or norm_map.get(
                    normalize_persian_text(col_str).lower()
                )
                if target_col is None:
                    if column_mapping:
                        continue  # Ignore unmapped informational columns when explicit mapping is given
                    raise ValueError(f'ستون ناشناخته برای {model.__name__}: {col_str}')
                mapped_row[target_col] = val

            # Determine match target
            existing_obj: models.Model | None = None
            match_key_norm: str | None = None

            if match_by == 'id':
                raw_id = mapped_row.get('id')
                if raw_id is not None and str(raw_id).strip() != '':
                    pk_dec = parse_localized_decimal(raw_id)
                    if pk_dec != pk_dec.to_integral_value():
                        raise ValueError(f'شناسه ردیف نامعتبر است: {raw_id!r}')
                    existing_obj = existing_by_id.get(int(pk_dec))
            else:
                raw_match = mapped_row.get(match_by)
                if raw_match is not None and str(raw_match).strip() != '':
                    match_key_norm = normalize_persian_text(str(raw_match))
                    existing_obj = existing_by_key.get(match_key_norm)

            # Respect mode
            if existing_obj is not None and mode == 'create_only':
                unchanged += 1
                continue
            if existing_obj is None and mode == 'update_only':
                unchanged += 1
                continue

            # Coerce all editable fields in mapped_row
            coerced_data: dict[str, Any] = {}
            for key, raw_val in mapped_row.items():
                if key == 'id':
                    continue
                field = editable_fields.get(key)
                if field is None:
                    raise ValueError(f'فیلد غیرقابل ویرایش یا نامعتبر: {key}')
                attname, coerced_val = coerce_field_value(
                    field,
                    raw_val,
                    cafe,
                    key_used=key,
                    normalize_text=True,
                )
                coerced_data[attname] = coerced_val

            if existing_obj is not None:
                # UPDATE path
                if int(existing_obj.pk) in seen_update_ids:
                    raise ValueError(f'رکورد #{existing_obj.pk} بیش از یک بار در فایل تکرار شده است.')

                fields_by_attname = {f.attname: f for f in model._meta.concrete_fields}
                changed_fields: dict[str, Any] = {}
                for attname, new_val in coerced_data.items():
                    field = fields_by_attname[attname]
                    old_val = getattr(existing_obj, attname)
                    if not _values_equal(field, old_val, new_val):
                        changed_fields[attname] = new_val

                if not changed_fields:
                    unchanged += 1
                    continue

                # Dry-run validation on cloned in-memory instance (never saves)
                candidate = clone_model_instance(existing_obj)
                for attname, new_val in changed_fields.items():
                    setattr(candidate, attname, new_val)
                candidate.full_clean()

                serialized_changes = {
                    k: serialize_field_value(v) for k, v in changed_fields.items()
                }
                before_snap = {
                    k: serialize_field_value(getattr(existing_obj, k))
                    for k in changed_fields
                }

                seen_update_ids.add(int(existing_obj.pk))
                planned_ops.append({
                    'op': 'update',
                    'id': int(existing_obj.pk),
                    'data': serialized_changes,
                })
                diff.append({
                    'entity': model.__name__,
                    'op': 'update',
                    'id': int(existing_obj.pk),
                    'before': before_snap,
                    'after': serialized_changes,
                })
                to_update += 1

            else:
                # CREATE path
                if match_key_norm:
                    if match_key_norm in seen_create_keys:
                        raise ValueError(f'مقدار تکراری «{match_key_norm}» در فایل ورودی.')

                candidate = model()
                if model_has_cafe_fk(model):
                    setattr(candidate, 'cafe', cafe)
                if model_has_created_by_fk(model) and getattr(candidate, 'created_by_id', None) is None:
                    setattr(candidate, 'created_by', ctx.user)

                for attname, val in coerced_data.items():
                    setattr(candidate, attname, val)

                if model is KukerItem and not getattr(candidate, 'key', ''):
                    candidate.key = unique_item_key(cafe, getattr(candidate, 'name', '') or 'item')

                candidate.full_clean()

                if match_key_norm:
                    seen_create_keys.add(match_key_norm)

                serialized_data = {
                    k: serialize_field_value(v) for k, v in coerced_data.items()
                }
                planned_ops.append({
                    'op': 'create',
                    'data': serialized_data,
                })
                diff.append({
                    'entity': model.__name__,
                    'op': 'create',
                    'before': None,
                    'after': serialized_data,
                })
                to_create += 1

        except ValidationError as exc:
            row_errors.append({'row_index': idx, 'error': _format_validation_error(exc)})
        except (ValueError, TypeError) as exc:
            row_errors.append({'row_index': idx, 'error': str(exc)})

    summary_counts = {
        'total_rows': len(parsed_rows),
        'to_create': to_create,
        'to_update': to_update,
        'unchanged': unchanged,
        'errors': len(row_errors),
    }

    max_batch = int(getattr(settings, 'MCP_MAX_BATCH_ROWS', 500))
    if len(planned_ops) > max_batch:
        raise ValueError(
            f'تعداد تغییرات ({len(planned_ops)}) از سقف مجاز ({max_batch}) بیشتر است.'
        )

    if not planned_ops:
        return {
            'status': 'no_changes',
            'proposal_id': None,
            'approval_url': None,
            'summary_counts': summary_counts,
            'row_errors': row_errors,
            'warnings': warnings,
        }

    if row_errors:
        warnings.append(
            f'{len(row_errors)} ردیف دارای خطای اعتبارسنجی بودند و از این پیشنهاد کنار گذاشته شدند.'
        )

    payload = {
        'target_model': model.__name__,
        'match_by': match_by,
        'mode': mode,
        'operations': planned_ops,
    }
    expected_hash = _excel_import_state_hash(payload, cafe)
    human_summary = (
        f'پیشنهاد ورود گروهی {model.__name__} در کافه {cafe.name} '
        f'({to_create} ایجاد، {to_update} ویرایش، {unchanged} بدون تغییر، {len(row_errors)} خطا)'
    )

    proposal = create_pending_change(
        ctx,
        proposal_type='excel_import',
        cafe=cafe,
        reason=reason,
        human_summary=human_summary,
        payload=payload,
        diff=diff,
        warnings=warnings,
        record_count=len(planned_ops),
        expected_state_hash=expected_hash,
        base_url=base_url,
    )
    proposal['summary_counts'] = summary_counts
    proposal['row_errors'] = row_errors
    return proposal


def register_import_tools() -> None:
    """Register excel_import safety handler and propose_excel_import MCP tool (idempotent)."""
    register_proposal_handler(
        'excel_import',
        _execute_excel_import,
        _excel_import_state_hash,
        requires_backup=True,
    )

    register_tool(
        McpToolSpec(
            name='propose_excel_import',
            description=(
                'Validate and stage a bulk Excel (.xlsx), CSV, or JSON-rows import into a Tier-3 '
                'master catalog or product/recipe model with Persian/Arabic normalization. '
                'Never mutates the database directly; creates a pending change proposal requiring '
                'out-of-band human approval with automatic pre-change backup.'
            ),
            input_schema={
                'type': 'object',
                'properties': {
                    'cafe_code': {'type': 'string', 'description': 'Active cafe code.'},
                    'target_model': {
                        'type': 'string',
                        'description': 'Target Tier-3 model name (e.g. Product, Category, Unit, Supplier, KukerItem).',
                    },
                    'reason': {'type': 'string', 'description': 'Business justification for this import.'},
                    'rows': {
                        'type': 'array',
                        'items': {'type': 'object'},
                        'description': 'Optional JSON rows (mutually exclusive with file_base64).',
                    },
                    'file_base64': {
                        'type': 'string',
                        'description': 'Optional Base64-encoded .xlsx or .csv file (max 5 MB decoded).',
                    },
                    'file_format': {
                        'type': 'string',
                        'enum': ['xlsx', 'csv'],
                        'description': 'File format when file_base64 is supplied.',
                    },
                    'column_mapping': {
                        'type': 'object',
                        'additionalProperties': {'type': 'string'},
                        'description': 'Optional {header_name: model_field} mapping.',
                    },
                    'match_by': {
                        'type': 'string',
                        'default': 'name',
                        'description': 'Field used to match existing records (default: name).',
                    },
                    'mode': {
                        'type': 'string',
                        'enum': ['create_only', 'update_only', 'upsert'],
                        'default': 'upsert',
                    },
                },
                'required': ['cafe_code', 'target_model', 'reason'],
                'additionalProperties': False,
            },
            handler=_propose_excel_import_handler,
            requires_write=True,
            annotations=dict(_WRITE_PROPOSAL_ANNOTATIONS),
        )
    )
