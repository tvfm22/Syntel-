"""تعیین خودکار انبار مقصد پیش‌فرض برای محصولات بر اساس دسته‌بندی و نام کالا."""
from __future__ import annotations

import re

from ..models.inventory import Warehouse


def _normalize_persian(text: str | None) -> str:
    """نرمال‌سازی حروف عربی/فارسی، نیم‌فاصله و فاصله‌های اضافی برای تطبیق دقیق."""
    if not text:
        return ''
    s = str(text)
    s = s.replace('ي', 'ی').replace('ك', 'ک').replace('\u200c', ' ')
    s = re.sub(r'\s+', ' ', s).strip()
    return s


def _category_full_name(category) -> str:
    if category is None:
        return ''
    parts = []
    seen = set()
    cur = category
    while cur is not None and getattr(cur, 'pk', id(cur)) not in seen:
        seen.add(getattr(cur, 'pk', id(cur)))
        if getattr(cur, 'name', None):
            parts.append(cur.name)
        cur = getattr(cur, 'parent', None)
    return _normalize_persian(' '.join(parts))


def resolve_warehouse_key(product_name: str | None, category) -> str:
    """بازگرداندن کلید انبار مقصد پیش‌فرض: 'central' | 'positive' | 'negative'."""
    p_name = _normalize_persian(product_name)
    cat_name = _category_full_name(category)

    # ۱. دستهٔ میوه، صیفی‌جات، سبزیجات و قارچ (به‌جز «میوه خشک» در دسته خشکبار)
    is_produce = (
        ('صیفی' in cat_name)
        or ('سبزی' in cat_name)
        or ('تره بار' in cat_name)
        or ('میوه' in cat_name and 'خشک' not in cat_name)
    )
    if is_produce:
        negative_produce = (
            'توت فرنگی منجمد',
            'توت فرنگی مجمد',
            'آلبالو منجمد',
            'آلبالو مجمد',
            'ردکارنت',
            'زرشک',
        )
        if any(k in p_name for k in negative_produce) or ('انبه' in p_name and ('منجمد' in p_name or 'مجمد' in p_name)):
            return 'negative'
        return 'positive'

    # ۲. دستهٔ لبنیات و تخم‌مرغ (پیش از گوشت بررسی می‌شود تا «تخم مرغ» با «مرغ» اشتباه نشود)
    is_dairy = ('لبنیات' in cat_name) or ('تخم مرغ' in cat_name)
    if is_dairy:
        negative_dairy = (
            'کره حیوانی',
            'پنیر پیتزا تهران ناپول',
            'پنیر پارمسان',
            'پنیر چدار',
        )
        if any(k in p_name for k in negative_dairy):
            return 'negative'

        if (
            'شیر عسل' in p_name
            or 'شیر بادام' in p_name
            or 'دوغ' in p_name
            or p_name.startswith('خامه')
        ):
            return 'central'

        return 'positive'

    # ۳. دستهٔ گوشت، مرغ، آبزیان و فرآورده‌های پروتئینی
    is_meat = ('گوشت' in cat_name) or ('پروتئین' in cat_name) or bool(re.search(r'(?<!تخم )مرغ', cat_name))
    if is_meat:
        if (
            'سوسیس شکاری' in p_name
            or 'سویسیس شکاری' in p_name
            or ('هات داگ' in p_name and 'پرسنلی' in p_name)
        ):
            return 'positive'
        return 'negative'

    # ۴. سایر دسته‌بندی‌ها
    return 'central'


def find_cafe_warehouses_by_key(cafe, warehouse_qs=None) -> dict[str, Warehouse]:
    """یافتن انبارهای استاندارد کافه با کلیدهای central / positive / negative."""
    if cafe is None:
        return {}
    qs = warehouse_qs if warehouse_qs is not None else Warehouse.objects
    warehouses = list(qs.filter(cafe=cafe, is_active=True).order_by('id'))
    result: dict[str, Warehouse] = {}
    for wh in warehouses:
        norm = _normalize_persian(wh.name)
        if 'central' not in result and 'انبار مرکزی' in norm:
            result['central'] = wh
        elif 'positive' not in result and 'سردخانه مثبت' in norm:
            result['positive'] = wh
        elif 'negative' not in result and 'سردخانه منفی' in norm:
            result['negative'] = wh
    return result


def resolve_default_destination_warehouse(
    product_name: str | None,
    category,
    cafe,
    warehouse_map: dict[str, Warehouse] | None = None,
) -> Warehouse | None:
    """تعیین آبجکت Warehouse پیش‌فرض برای یک محصول در کافهٔ مشخص."""
    if cafe is None:
        return None
    wh_map = warehouse_map if warehouse_map is not None else find_cafe_warehouses_by_key(cafe)
    if not wh_map:
        return None
    key = resolve_warehouse_key(product_name, category)
    return wh_map.get(key) or wh_map.get('central')
