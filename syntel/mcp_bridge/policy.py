"""Four-tier model access policy, sensitive field redaction, and multi-cafe queryset scoping."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from django.apps import apps
from django.db import models
from django.db.models import Q, QuerySet

from purchases.models import Cafe, User

TIER_BLOCKED = 'blocked'
TIER_READ_ONLY = 'read_only'
TIER_DOMAIN_ONLY = 'domain_only'
TIER_CONTROLLED_WRITE = 'controlled_write'

SENIOR_ROLES = frozenset({'ceo', 'manager', 'admin'})

SENSITIVE_FIELD_NAMES = frozenset({
    'password',
    'key_hash',
    'token_hash',
    'secret',
    'client_secret_hash',
    'session_data',
    'access_token_hash',
    'refresh_token_hash',
    'code_hash',
})

_SENSITIVE_FIELD_SUFFIXES = (
    '_password',
    '_secret',
    '_token_hash',
    '_key_hash',
    'secret_hash',
)

TIER_3_CATALOG_MODELS = frozenset({
    'Category',
    'Unit',
    'Supplier',
    'Department',
    'Warehouse',
    'PaymentLocation',
    'PaymentType',
    'PaymentAccount',
    'MenuSection',
    'AssetCategory',
    'AssetCatalog',
})

TIER_3_PRODUCT_RECIPE_MODELS = frozenset({
    'Product',
    'KukerItem',
    'KukerRecipeLine',
})

TIER_2_DOMAIN_MODELS = frozenset({
    'WarehouseVoucher',
    'WarehouseVoucherItem',
    'StockItem',
})

_TIER_3_ALL_MODELS = TIER_3_CATALOG_MODELS | TIER_3_PRODUCT_RECIPE_MODELS

_BLOCKED_MODEL_KEYS = frozenset({
    ('sessions', 'Session'),
    ('auth', 'Permission'),
    ('auth', 'Group'),
    ('contenttypes', 'ContentType'),
    ('admin', 'LogEntry'),
    ('authtoken', 'Token'),
    ('authtoken', 'TokenProxy'),
    ('mcp_bridge', 'McpApiKey'),
    ('mcp_bridge', 'McpOAuthCode'),
    ('mcp_bridge', 'McpOAuthToken'),
    ('mcp_bridge', 'McpOAuthClient'),
    ('mcp_bridge', 'McpSettings'),
})

_BLOCKED_STATIC_TABLES = frozenset({
    'django_migrations',
    'django_session',
    'authtoken_token',
    'auth_permission',
    'auth_group',
    'django_content_type',
    'django_admin_log',
    'mcp_bridge_mcpapikey',
    'mcp_bridge_mcpapikey_allowed_cafes',
    'mcp_bridge_mcpoauthcode',
    'mcp_bridge_mcpoauthtoken',
    'mcp_bridge_mcpoauthclient',
    'mcp_bridge_mcpsettings',
})

_ACCESSIBLE_APP_LABELS = ('purchases', 'mcp_bridge')

# Verified single-path ORM lookups to Cafe.id for purchases & mcp_bridge models.
_SIMPLE_CAFE_ID_PATHS: dict[str, str] = {
    'Cafe': 'id',
    'User': 'cafe_id',
    # Direct cafe ForeignKey models
    'Department': 'cafe_id',
    'Requester': 'cafe_id',
    'Unit': 'cafe_id',
    'Category': 'cafe_id',
    'Product': 'cafe_id',
    'Supplier': 'cafe_id',
    'PurchaseRequest': 'cafe_id',
    'WarehouseRequest': 'cafe_id',
    'PurchaseDraft': 'cafe_id',
    'Invoice': 'cafe_id',
    'InvoiceIssue': 'cafe_id',
    'PaymentLocation': 'cafe_id',
    'PaymentType': 'cafe_id',
    'Debt': 'cafe_id',
    'PaymentAccount': 'cafe_id',
    'Warehouse': 'cafe_id',
    'WarehouseVoucher': 'cafe_id',
    'Notification': 'cafe_id',
    'MenuSection': 'cafe_id',
    'KukerItem': 'cafe_id',
    'CogsReport': 'cafe_id',
    'AssetCategory': 'cafe_id',
    'AssetCatalog': 'cafe_id',
    'DepartmentAssetStock': 'cafe_id',
    'AssetUnit': 'cafe_id',
    'AssetAudit': 'cafe_id',
    'AssetMovement': 'cafe_id',
    'ReconciliationPeriod': 'cafe_id',
    'McpPendingChange': 'cafe_id',
    'McpAuditLog': 'cafe_id',
    # Indirect ForeignKey paths verified against syntel/purchases/models/
    'ActivityLog': 'request__cafe_id',
    'PriceHistory': 'product__cafe_id',
    'SupplierEvaluation': 'supplier__cafe_id',
    'PurchaseItem': 'request__cafe_id',
    'WarehouseRequestItem': 'warehouse_request__cafe_id',
    'StockRequest': 'purchase_item__request__cafe_id',
    'StockRequestItem': 'stock_request__purchase_item__request__cafe_id',
    'PurchaseDraftItem': 'draft__cafe_id',
    'OfficerAssignment': 'item__request__cafe_id',
    'PurchaseOrder': 'request__cafe_id',
    'PurchaseOrderItem': 'order__request__cafe_id',
    'InvoiceItem': 'invoice__cafe_id',
    'PurchaseInvoice': 'request__cafe_id',
    'PaymentAllocation': 'invoice__cafe_id',
    'WarehouseVoucherItem': 'voucher__cafe_id',
    'KukerRecipeLine': 'item__cafe_id',
    'CogsReportLine': 'report__cafe_id',
    'KukerItemCostHistory': 'item__cafe_id',
    'AssetAuditItem': 'audit__cafe_id',
    'PeriodInventoryCount': 'period__cafe_id',
    'PeriodWarehouseAuditMode': 'period__cafe_id',
}

# Models with nullable or multi-branch cafe paths: (Q-builder, requires_distinct).
_COMPLEX_CAFE_FILTERS: dict[str, tuple[Callable[[list[int]], Q], bool]] = {
    'StockItem': (
        lambda ids: Q(warehouse__cafe_id__in=ids) | Q(warehouse__isnull=True, product__cafe_id__in=ids),
        False,
    ),
    'StockTransaction': (
        lambda ids: (
            Q(stock_item__warehouse__cafe_id__in=ids)
            | Q(stock_item__warehouse__isnull=True, stock_item__product__cafe_id__in=ids)
        ),
        False,
    ),
    'Payment': (
        lambda ids: (
            Q(invoice__cafe_id__in=ids)
            | Q(invoices__cafe_id__in=ids)
            | Q(allocations__invoice__cafe_id__in=ids)
            | Q(invoice__isnull=True, payment_location__cafe_id__in=ids)
        ),
        True,
    ),
    'DebtPayment': (
        lambda ids: Q(cafe_id__in=ids) | Q(cafe__isnull=True, debt__cafe_id__in=ids),
        False,
    ),
    'ProductPriceEntry': (
        lambda ids: Q(cafe_id__in=ids) | Q(cafe__isnull=True, product__cafe_id__in=ids),
        False,
    ),
}


def is_senior_mcp_user(user: User | None) -> bool:
    """Return True iff user is authenticated, active, and superuser or senior role."""
    if user is None:
        return False
    if not getattr(user, 'is_authenticated', False) or not getattr(user, 'is_active', False):
        return False
    return bool(getattr(user, 'is_superuser', False) or getattr(user, 'role', None) in SENIOR_ROLES)


def get_model_tier(model: type[models.Model]) -> str:
    """Classify a Django model into its MCP access tier (defaults to read_only)."""
    app_label = model._meta.app_label
    model_name = model.__name__
    db_table = (model._meta.db_table or '').lower()

    if (app_label, model_name) in _BLOCKED_MODEL_KEYS or db_table == 'django_migrations':
        return TIER_BLOCKED

    if app_label == 'purchases':
        if model_name in TIER_2_DOMAIN_MODELS:
            return TIER_DOMAIN_ONLY
        if model_name in _TIER_3_ALL_MODELS:
            return TIER_CONTROLLED_WRITE

    return TIER_READ_ONLY


def _iter_project_models() -> list[type[models.Model]]:
    return [
        model
        for model in apps.get_models()
        if model._meta.app_label in _ACCESSIBLE_APP_LABELS
    ]


def get_model_by_name(model_name: str) -> type[models.Model]:
    """Resolve an accessible model case-insensitively by ModelName or app_label.ModelName."""
    normalized = (model_name or '').strip().lower()
    if not normalized:
        raise ValueError('Model name cannot be empty.')

    use_qualified = '.' in normalized
    for model in _iter_project_models():
        candidate = (
            f'{model._meta.app_label}.{model.__name__}'.lower()
            if use_qualified
            else model.__name__.lower()
        )
        if candidate == normalized:
            if get_model_tier(model) == TIER_BLOCKED:
                raise ValueError(f'Model {model.__name__} is blocked from MCP access.')
            return model

    raise ValueError(f'Unknown MCP model: {model_name}')


def list_accessible_models() -> list[type[models.Model]]:
    """Return all non-blocked models in purchases and mcp_bridge sorted by model name."""
    models_list = [
        model
        for model in _iter_project_models()
        if get_model_tier(model) != TIER_BLOCKED
    ]
    return sorted(models_list, key=lambda m: m.__name__)


def is_table_blocked(table_name: str) -> bool:
    """Return True if table_name belongs to django_migrations or any Tier-0 blocked model."""
    normalized = (table_name or '').strip().strip('"').strip('`').lower()
    if not normalized:
        return False

    blocked_tables = set(_BLOCKED_STATIC_TABLES)
    for model in apps.get_models():
        if get_model_tier(model) == TIER_BLOCKED:
            blocked_tables.add(model._meta.db_table.lower())
            for m2m in model._meta.many_to_many:
                through = m2m.remote_field.through
                if through is not None:
                    blocked_tables.add(through._meta.db_table.lower())

    return normalized in blocked_tables


def is_sensitive_field(field_name: str) -> bool:
    """Return True if field_name is a secret/credential field that must be redacted."""
    lower = (field_name or '').strip().lower()
    return lower in SENSITIVE_FIELD_NAMES or lower.endswith(_SENSITIVE_FIELD_SUFFIXES)


def _redact_value(value: Any) -> Any:
    if isinstance(value, dict):
        return redact_record_dict(value)
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    return value


def redact_record_dict(data: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of data with all sensitive keys removed (recursively for nested dicts)."""
    return {
        key: _redact_value(value)
        for key, value in data.items()
        if not is_sensitive_field(str(key))
    }


def model_supports_deactivate(model: type[models.Model]) -> bool:
    """Return True iff the model defines a concrete 'is_active' field."""
    return any(field.name == 'is_active' for field in model._meta.concrete_fields)


def resolve_allowed_cafes(user: User, explicit_cafe_ids: list[int] | None) -> tuple[bool, list[int]]:
    """Compute (is_global, allowed_cafe_ids) for a user, never expanding beyond their own cafe."""
    if user is None or not getattr(user, 'is_authenticated', False):
        return False, []

    user_cafe_id = getattr(user, 'cafe_id', None)
    is_global_capable = bool(
        getattr(user, 'is_superuser', False)
        or (user_cafe_id is None and getattr(user, 'role', None) in User.CAFE_SELECTION_ROLES)
    )

    explicit_ids = sorted({int(cid) for cid in explicit_cafe_ids if cid is not None}) if explicit_cafe_ids else []

    if is_global_capable:
        if not explicit_ids:
            return True, []
        return False, explicit_ids

    user_cafes = {user_cafe_id} if user_cafe_id is not None else set()
    if explicit_ids:
        return False, sorted(set(explicit_ids) & user_cafes)
    return False, sorted(user_cafes)


def resolve_cafe_for_operation(cafe_code: str, is_global: bool, allowed_cafe_ids: list[int]) -> Cafe:
    """Fetch an active Cafe by code and enforce cafe authorization."""
    code = (cafe_code or '').strip()
    if not code:
        raise ValueError('Cafe code is required.')

    cafe = Cafe.objects.filter(code=code, is_active=True).first()
    if cafe is None:
        raise ValueError(f'Active cafe not found for code: {cafe_code}')

    if not is_global and cafe.id not in allowed_cafe_ids:
        raise PermissionError(f'Access denied for cafe: {cafe_code}')

    return cafe


def _has_direct_cafe_fk(model: type[models.Model]) -> bool:
    return any(
        f.name == 'cafe' and f.related_model is Cafe
        for f in model._meta.concrete_fields
    )


def _ensure_cafe_scoping_supported(model: type[models.Model]) -> None:
    model_name = model.__name__
    if (
        model_name not in _COMPLEX_CAFE_FILTERS
        and model_name not in _SIMPLE_CAFE_ID_PATHS
        and not _has_direct_cafe_fk(model)
    ):
        raise PermissionError(f'Model {model_name} has no verifiable cafe scoping path.')


def _apply_cafe_filter(qs: QuerySet, cafe_ids: list[int]) -> QuerySet:
    model = qs.model
    model_name = model.__name__

    if model_name in _COMPLEX_CAFE_FILTERS:
        q_builder, needs_distinct = _COMPLEX_CAFE_FILTERS[model_name]
        filtered = qs.filter(q_builder(cafe_ids))
        return filtered.distinct() if needs_distinct else filtered

    lookup = _SIMPLE_CAFE_ID_PATHS.get(model_name)
    if lookup is None:
        if not _has_direct_cafe_fk(model):
            raise PermissionError(f'Model {model_name} has no verifiable cafe scoping path.')
        lookup = 'cafe_id'

    return qs.filter(**{f'{lookup}__in': cafe_ids})


def scope_queryset_to_cafes(
    qs: QuerySet,
    is_global: bool,
    allowed_cafe_ids: list[int],
    cafe_code: str | None = None,
) -> QuerySet:
    """Enforce multi-cafe isolation on a queryset (fail-closed if no verifiable cafe path)."""
    if cafe_code:
        cafe = resolve_cafe_for_operation(cafe_code, is_global, allowed_cafe_ids)
        return _apply_cafe_filter(qs, [cafe.id])

    if not is_global:
        if not allowed_cafe_ids:
            _ensure_cafe_scoping_supported(qs.model)
            return qs.none()
        return _apply_cafe_filter(qs, allowed_cafe_ids)

    return qs
