# ─────────────────────────────────────────────────────────────────────────────
# سرویس مرکزی انبار — تنها مسیر نهایی‌سازی و برگشت حواله‌های انبار
# ─────────────────────────────────────────────────────────────────────────────
# مسئولیت: اعمال اثر نهایی یک حوالهٔ انبار (WarehouseVoucher) روی موجودی و ثبت
# ردیف‌های تغییرناپذیر StockTransaction، و برگشت (reverse) حواله‌ها.
#
# قواعد:
#  1. نهایی‌سازی:
#     - نوع‌های روتین (issue, receipt, return, transfer, waste, sale,
#       direct_delivery): از وضعیت «ثبت‌شده» (submitted) پذیرفته می‌شوند؛ اگر
#       حواله تأیید را هم طی کرده باشد («تأییدشده») نیز پذیرفته است — تأیید برای
#       این نوع‌ها اختیاری است و لازم نیست هر حواله‌ای از approved بگذرد.
#     - حوالهٔ تعدیل (adjustment) و هر حوالهٔ «نیازمند تأیید» (requires_approval —
#       مثلاً ضایعات بالای آستانه): فقط از وضعیت «تأییدشده» (با approver و
#       approved_at) پذیرفته می‌شوند؛ در غیر این صورت رد می‌شود.
#  2. همهٔ عملیات در transaction.atomic() با select_for_update روی خود حواله و
#     قلم‌های موجودیِ درگیر انجام می‌شود؛ اعتبارسنجی کامل (کافه، انبار،
#     محصول+برند، واحد، نرخ تبدیل، مقدار، کفایت موجودی) پیش از هر نوشتن.
#  3. ایدمپوتنت: نهایی‌سازیِ حوالهٔ از قبل نهایی‌شده بدون هیچ اثری بازگردانده
#     می‌شود (duplicate POST، refresh، retry و race همگی بی‌اثرند).
#  4. موجودی منفی مجاز نیست مگر قانونِ نام‌گذاری‌شدهٔ ALLOW_NEGATIVE_STOCK.
#  5. برای هر (قلم، موجودی) یک StockTransaction تغییرناپذیر ساخته می‌شود که با
#     FK و reference_type='warehouse_voucher' به همان حواله ارجاع دارد.
#  6. برگشت: یک حوالهٔ آینه‌ای می‌سازد (همان نوع و اقلام، reverses → حوالهٔ اصلی)
#     و آن را نهایی می‌کند؛ اثر روی موجودی معکوسِ حوالهٔ اصلی است و حوالهٔ اصلی
#     به «برگشت‌خورده» می‌رود.
#
# خارج از دامنه: مسیر تامین درخواست انبار (process_warehouse_request در views)
# از این سرویس استفاده نمی‌کند و روی مکانیزم فعلی خودش (تراکنش اتمیک + گارد
# کفایت موجودی) دست‌نخورده می‌ماند.
# ─────────────────────────────────────────────────────────────────────────────

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.db import IntegrityError, models, transaction
from django.db.models import Q
from django.utils import timezone

from purchases.models import (
    OfficerAssignment,
    Product,
    PurchaseItem,
    StockItem,
    StockRequestItem,
    StockTransaction,
    Warehouse,
    WarehouseVoucher,
    WarehouseVoucherItem,
)
from purchases.services.units import (
    convert_quantity,
    unit_conversion_factor,
    units_are_compatible,
)

logger = logging.getLogger(__name__)

# تلورانس مقایسهٔ اعشار (مقدار پایه در مقابل مقدار تجاری × نرخ تبدیل)
_DECIMAL_EPSILON = Decimal('0.0001')


class InventoryServiceError(Exception):
    """خطای پایهٔ سرویس انبار"""


class VoucherStateError(InventoryServiceError):
    """حواله در وضعیتی نیست که این عملیات روی آن معنا داشته باشد"""


class VoucherValidationError(InventoryServiceError):
    """اعتبارسنجی سند/قلم‌ها رد شد (کافه، انبار، برند، واحد، تبدیل، مقدار)"""


class InsufficientStockError(VoucherValidationError):
    """موجودی انبار برای این حرکت کافی نیست"""


class StockScopeError(InventoryServiceError):
    """موجودیِ انبار درخواستی متعلق به کافهٔ دیگری است (یا بدون انبار است)"""


class ReopenNotAllowedError(InventoryServiceError):
    """بازگشایی در این وضعیت مجاز نیست (قبلاً انجام شده، دریافت تأیید شده، ...)"""


# ── قانونِ نام‌گذاری‌شدهٔ موجودی منفی ──────────────────────────────────────────
# هیچ قانون تجاری فعلی اجازهٔ موجودی منفی نمی‌دهد: هر حرکت خروجی (حوالهٔ خروج،
# فروش، ضایعات، سمتِ خروجِ انتقال، برگشتِ یک ورود، تعدیلِ منفی) باید با موجودیِ
# فعلی پوشش داده شود. اگر روزی قانونی اضافه شد (مثلاً «تلورانس منفی برای تعدیلِ
# اصلاحی»)، باید همین‌جا با نام به این مجموعه افزوده شود؛ هرگز بی‌نام و بی‌صدا.
ALLOW_NEGATIVE_STOCK: frozenset[str] = frozenset()



@dataclass(frozen=True)
class FinalizeResult:
    """نتیجهٔ نهایی‌سازی/برگشت.

    applied=False یعنی ایدمپوتنت: حواله از قبل نهایی‌شده بود و چیزی اعمال نشد.
    """
    voucher: WarehouseVoucher
    applied: bool = True
    stock_transactions: tuple = ()
    is_reversal: bool = False


@dataclass(frozen=True)
class EditResult:
    """نتیجهٔ ویرایش حوالهٔ نهایی‌شده با ثبت تراکنش‌های اصلاحی."""
    voucher: WarehouseVoucher
    stock_transactions: tuple = ()
    changed_stock: bool = False


@dataclass
class _PlannedMovement:
    """یک حرکت واحد: قلم حواله → موجودی انبار با دلتای علامت‌دار (مثبت=افزایش)"""
    item: WarehouseVoucherItem
    stock_item: StockItem
    delta: Decimal
    tx_type: str

    @property
    def stock_item_id(self):
        return self.stock_item.id


def _change_stock_quantity(stock_item_id, delta, allow_negative=False):
    """اعمال اتمیک دلتا روی موجودی انبار (واحد پایه).

    باید داخل transaction.atomic() اجرا شود. با یک دستور UPDATE و گارد کفایت
    انجام می‌شود تا آپدیت همزمان دو کاربر (read-modify-write بدون قفل) گم نشود
    و موجودی منفی نشود — روی SQLite و PostgreSQL هر دو امن است.

    بازگشت: (موفق, موجودی قبلی, موجودی جدید) — در عدم کفایت (False, None, None)
    """
    now = timezone.now()
    qs = StockItem.objects.filter(id=stock_item_id)
    if delta >= 0 or allow_negative:
        updated = qs.update(quantity=models.F('quantity') + delta, last_updated=now)
    else:
        updated = qs.filter(quantity__gte=-delta).update(
            quantity=models.F('quantity') + delta,
            last_updated=now,
        )
    if not updated:
        return False, None, None
    fresh = StockItem.objects.select_related('product').get(id=stock_item_id)
    return True, fresh.quantity - delta, fresh.quantity


def apply_stock_delta(stock_item, delta, *, cafe, created_by=None,
                      reference_type='', reference_id=None, description=''):
    """تنها نقطهٔ مجازِ تغییر موجودی خارج از جریان حواله."""
    if cafe is None:
        raise StockScopeError('کافهٔ فعال یافت نشد؛ تغییر موجودی مجاز نیست.')
    if stock_item is None:
        raise StockScopeError('موجودی انبار تعیین نشده است.')
    if delta is None or Decimal(str(delta)) == 0:
        raise VoucherValidationError('مقدار تغییر موجودی نمی‌تواند صفر باشد.')
    if stock_item.warehouse_id is None:
        raise StockScopeError(
            f'موجودیِ «{stock_item.product.name}» به هیچ انباری متصل نیست.')
    if stock_item.warehouse.cafe_id != cafe.id:
        raise StockScopeError(
            f'موجودی «{stock_item.product.name}» متعلق به کافهٔ دیگری است.')

    with transaction.atomic():
        allow_negative = (
            Decimal(str(delta)) < 0
            and Warehouse.objects.filter(
                id=stock_item.warehouse_id, allow_negative_stock=True
            ).exists()
        )
        ok, prev_qty, new_qty = _change_stock_quantity(
            stock_item.id, delta, allow_negative=allow_negative
        )
        if not ok:
            raise InsufficientStockError(stock_item.product.name)
        return StockTransaction.objects.create(
            stock_item=stock_item,
            transaction_type=_tx_type_for('', delta),
            quantity=abs(delta),
            unit=stock_item.unit,
            reference_type=reference_type,
            reference_id=reference_id,
            description=description,
            created_by=created_by,
            previous_quantity=prev_qty,
            new_quantity=new_qty,
        )


def reopen_officer_assignments(item, *, cafe, reopened_by=None, reason=''):
    """بازگشایی تخصیص‌های تامین‌شدهٔ مسئول انبار با ردیف ممیزی جبرانی.

    - هیچ StockTransaction حذف نمی‌شود؛ برای هر خروج اصلی یک ورود جبرانی با
      reference_type='officer_assignment_reopen' ساخته می‌شود.
    - تخصیص‌ها حذف نمی‌شوند؛ وضعیتشان به 'reopened' می‌رود تا سابقه بماند.
    - برای اقلام دارای خروج انبار، دلیل اجباری است و در description تراکنش جبرانی ثبت می‌شود.
      برای اقلام بدون خروج انبار (مانند ارجاع به خرید)، دلیل اختیاری است.
    - اگر دریافت توسط درخواست‌دهنده تأیید شده باشد، بازگشایی ممنوع است.
    - فقط خروج‌های همین قلم و همین کافه برمی‌گردند؛ هر خروج حداکثر یک‌بار.

    باید داخل transaction.atomic() صدا زده شود (خودش هم atomic تودرتو دارد).
    """
    reason = (reason or '').strip()
    if cafe is None:
        raise StockScopeError('کافهٔ فعال یافت نشد؛ بازگشایی مجاز نیست.')

    with transaction.atomic():
        locked_item = (
            PurchaseItem.objects.select_for_update(of=('self',))
            .select_related('request')
            .get(pk=item.pk)
        )
        if locked_item.request.cafe_id != cafe.id:
            raise StockScopeError('این قلم به کافهٔ دیگری تعلق دارد.')
        if locked_item.received_confirmed_at is not None:
            raise ReopenNotAllowedError(
                'دریافت این کالا توسط درخواست‌دهنده تأیید شده است؛ بازگشایی مجاز نیست.')

        assignments_qs = OfficerAssignment.objects.select_for_update(of=('self',)).filter(
            item=locked_item,
            target_role='warehouse',
            status__in=('fulfilled', 'returned', 'not_in_stock'),
        )
        if reopened_by is not None:
            assignments_qs = assignments_qs.filter(
                Q(assigned_to=reopened_by) | Q(assigned_to__isnull=True))
        assignments = list(assignments_qs)
        if not assignments:
            raise ReopenNotAllowedError(
                'این کالا قبلاً بازگشایی شده یا برای بازگشایی آماده نیست.')

        fulfilled_assigns = [a for a in assignments if a.status == 'fulfilled']
        original_txs = []
        if fulfilled_assigns:
            assign_ids = [a.id for a in assignments]
            other_fulfilled = OfficerAssignment.objects.filter(
                item=locked_item,
                target_role='warehouse',
                status='fulfilled',
            ).exclude(id__in=assign_ids).exists()

            base_out_qs = (
                StockTransaction.objects.select_for_update(of=('self',))
                .filter(
                    reference_type='officer_assignment',
                    reference_id=locked_item.id,
                    transaction_type='out',
                    stock_item__warehouse__cafe=cafe,
                )
                .select_related('stock_item')
                .order_by('id')
            )
            base_reopen_qs = StockTransaction.objects.filter(
                reference_type='officer_assignment_reopen',
                reference_id=locked_item.id,
                stock_item__warehouse__cafe=cafe,
            )

            officer_ids = {a.assigned_to_id for a in fulfilled_assigns if a.assigned_to_id is not None}
            has_unassigned = any(a.assigned_to_id is None for a in fulfilled_assigns)

            if officer_ids and not has_unassigned:
                matched_out = list(base_out_qs.filter(created_by_id__in=officer_ids))
                if not matched_out and not other_fulfilled:
                    matched_out = list(base_out_qs)
                    reopened_count = base_reopen_qs.count()
                else:
                    reopened_count = base_reopen_qs.filter(created_by_id__in=officer_ids).count()
            elif reopened_by is not None and other_fulfilled:
                matched_out = list(base_out_qs.filter(created_by_id=reopened_by.id))
                reopened_count = base_reopen_qs.filter(created_by_id=reopened_by.id).count()
            else:
                matched_out = list(base_out_qs)
                reopened_count = base_reopen_qs.count()

            uncompensated_txs = matched_out[reopened_count:]
            if not uncompensated_txs and matched_out:
                raise ReopenNotAllowedError('این کالا قبلاً بازگشایی شده است.')
            original_txs = uncompensated_txs

        if original_txs and not reason:
            raise ReopenNotAllowedError('دلیل بازگشایی الزامی است.')

        if not reason:
            if any(a.status == 'returned' for a in assignments):
                reason = 'حذف از لیست خرید و بازگشت به لیست انبار'
            elif any(a.status == 'not_in_stock' for a in assignments):
                reason = 'بازگشت از عدم تأمین به لیست انبار'
            else:
                reason = 'بازگشایی و بازگشت به لیست فعال انبار'

        for tx in original_txs:
            apply_stock_delta(
                tx.stock_item, tx.quantity,
                cafe=cafe, created_by=reopened_by,
                reference_type='officer_assignment_reopen',
                reference_id=locked_item.id,
                description=f'بازگشایی «{locked_item.name}» - دلیل: {reason}',
            )

        for assignment in assignments:
            assignment.status = 'reopened'
            assignment.notes = (
                (assignment.notes or '')
                + f' بازگشایی شد. دلیل: {reason}'
            )
            assignment.save(update_fields=['status', 'notes'])

        return len(original_txs)


_VOUCHER_PREFIX = {
    'receipt': 'RCV',
    'issue': 'ISS',
    'return': 'RET',
    'sale': 'SALE',
    'waste': 'WST',
    'transfer': 'TRF',
    'adjustment': 'ADJ',
    'direct_delivery': 'DLV',
}


def next_voucher_number(cafe_id, voucher_type):
    """شمارهٔ یکتای حواله برای این کافه (پیشوند بر اساس نوع) — با retry روی برخورد."""
    prefix = _VOUCHER_PREFIX.get(voucher_type, 'VC')
    existing_nums = WarehouseVoucher.objects.filter(
        cafe_id=cafe_id,
        voucher_number__startswith=f'{prefix}-',
    ).values_list('voucher_number', flat=True)
    max_seq = 0
    for num in existing_nums:
        tail = num[len(prefix) + 1:]
        if tail.isdigit():
            max_seq = max(max_seq, int(tail))
    for attempt in range(10):
        candidate = f'{prefix}-{max_seq + 1 + attempt:05d}'
        if not WarehouseVoucher.objects.filter(
                cafe_id=cafe_id, voucher_number=candidate).exists():
            return candidate
    return f'{prefix}-{uuid.uuid4().hex[:10].upper()}'


def _reversal_number(cafe_id, original_number):
    """شمارهٔ یکتای حوالهٔ برگشتی: «شماره‌ی اصلی-R» و در تصادم «-R2»، «-R3» و..."""
    base = f'{original_number}-R'
    number = base
    counter = 2
    while WarehouseVoucher.objects.filter(cafe_id=cafe_id, voucher_number=number).exists():
        number = f'{base}{counter}'
        counter += 1
    return number


def save_voucher_with_number(voucher, cafe_id=None, voucher_type=None, *, max_attempts=5):
    """ذخیرهٔ حوالهٔ جدید با تولید شمارهٔ یکتا و retry روی برخورد IntegrityError."""
    c_id = cafe_id if cafe_id is not None else voucher.cafe_id
    v_type = voucher_type or voucher.voucher_type
    last_exc = None
    for attempt in range(max_attempts):
        if not voucher.voucher_number or attempt > 0:
            voucher.voucher_number = next_voucher_number(c_id, v_type)
        try:
            with transaction.atomic():
                voucher.save()
            return voucher
        except IntegrityError as exc:
            last_exc = exc
            voucher.voucher_number = ''
    raise last_exc


def _resolve_stock_item(item, warehouse, allow_explicit, create_if_missing=False):
    """موجودی انبارِ هدف یک حرکت را تعیین می‌کند.

    - اگر قلم صریحاً موجودی انبار دارد: فقط سمتِ مبدأ از آن استفاده می‌شود
      (موجودیِ صریح یعنی «الان کجاست»). سمتِ مقصد (انتقال) با محصول در
      انبارِ مقصد یافت می‌شود.
    - وگرنه با (محصول، انبار) جست‌وجو می‌شود؛ چندتا = خطا (قلم باید
      صریحاً به موجودی انبار متصل شود).
    - نایافتنی: اگر create_if_missing باشد (سمتِ «ورود»ِ رسید/برگشتی) موجودیِ
      انبارِ نو با موجودیِ صفر ساخته می‌شود — رسیدِ کالای تازه به موجودیِ از
      پیش‌تعریف‌شده وابسته نیست؛ وگرنه خطای اعتبارسنجی.
    """
    if allow_explicit and item.stock_item_id:
        si = item.stock_item
        if si.warehouse_id != warehouse.id:
            raise VoucherValidationError(
                f'قلم «{item}»: موجودیِ انبارِ انتخابی در انبار «{warehouse.name}» نیست.')
        return si
    product_id = item.product_id or (item.stock_item_id and item.stock_item.product_id)
    qs = StockItem.objects.filter(warehouse_id=warehouse.id).select_related('product')
    if product_id:
        qs = qs.filter(product_id=product_id)
    matches = list(qs)
    if not matches:
        if create_if_missing and product_id:
            return StockItem.objects.create(
                product_id=product_id,
                warehouse=warehouse,
                unit_id=item.unit_id,
                quantity=Decimal('0'),
            )
        raise VoucherValidationError(
            f'قلم «{item}»: موجودیِ انبار برای این محصول در انبار «{warehouse.name}» یافت نشد.')
    if len(matches) > 1:
        raise VoucherValidationError(
            f'قلم «{item}»: چند موجودیِ انبار در انبار «{warehouse.name}» یافت شد — '
            f'قلم را صریحاً به موجودیِ انبار متصل کنید.')
    return matches[0]


def _plan_movements(v):
    """برنامهٔ حرکات سند: برای هر قلم، هر (انبار، دلتا) را به موجودیِ انبار پیوند می‌زند.

    جهتِ حرکت بر اساس نوع حواله:
      receipt  → +انبار مقصد          (ورود)
      issue    → −انبار مبدأ          (خروج)
      return   → +انبار مبدأ          (برگشتِ کالا به انبار = ورود)
      sale     → −انبار مبدأ          (فروش = خروج)
      waste    → −انبار مبدأ          (ضایعات = خروج)
      transfer → −مبدأ و +مقصد
      adjustment → علامتِ خودِ مقدار پایهٔ قلم (مثبت=افزایش، منفی=کاهش) روی انبار مبدأ
      direct_delivery → عبور از انبارِ مقصد (محل ورودِ کالای تازه‌خرید): +مقدار و
        سپس −مقدار روی همان انبار — خالصِ صفر، ولی سابقهٔ ورود و خروجِ کامل ثبت
        می‌شود و بخشِ گیرنده روی سند می‌ماند (تحویل مستقیم).
    حوالهٔ برگشتی (reverses): همهٔ علائم معکوس می‌شوند — اثر خالصِ «اصلی + برگشت» صفر است.
    """
    if v.voucher_type == 'adjustment':
        if not v.source_warehouse_id:
            raise VoucherValidationError(
                'حوالهٔ تعدیل باید انبارِ مبدأ (انبارِ موردِ تعدیل) داشته باشد.')

    # قفلِ قلم‌ها با حواله (ویرایشِ همزمانِ قلم‌ها با نهایی‌سازی تداخل نکند)
    items = list(v.items.select_for_update(of=('self',)).select_related(
        'product', 'unit',
        'stock_item__product',
        'stock_item__warehouse',
    ).order_by('id'))
    if not items:
        raise VoucherValidationError('حوالهٔ بدون قلم قابل نهایی‌سازی نیست.')

    cafe_id = v.cafe_id
    for wh in (v.source_warehouse, v.destination_warehouse):
        if wh and wh.cafe_id != cafe_id:
            raise VoucherValidationError(f'انبار «{wh.name}» متعلق به کافهٔ دیگری است.')
    if v.department_id and v.department.cafe_id is not None and v.department.cafe_id != cafe_id:
        raise VoucherValidationError(f'بخش «{v.department.name}» متعلق به کافهٔ دیگری است.')

    sign = -1 if v.reverses_id else 1
    plans: list[_PlannedMovement] = []

    for item in items:
        # ── پیوند محصول و موجودی ──
        if not (item.stock_item_id or item.product_id):
            raise VoucherValidationError(f'قلم «{item}» به محصول یا موجودیِ انبار متصل نیست.')
        if item.product_id and item.product.cafe_id is not None and item.product.cafe_id != cafe_id:
            raise VoucherValidationError(f'قلم «{item}»: محصول متعلق به کافهٔ دیگری است.')
        si = item.stock_item
        if item.product_id and si and si.product_id != item.product_id:
            raise VoucherValidationError(f'قلم «{item}»: محصول قلم با موجودیِ انبارِ انتخابی مطابقت ندارد.')

        # ── واحد ──
        if not item.unit_id:
            raise VoucherValidationError(f'قلم «{item}» واحد ندارد.')
        if item.unit and item.unit.cafe_id and item.unit.cafe_id != cafe_id:
            raise VoucherValidationError(f'قلم «{item}»: واحد متعلق به کافهٔ دیگری است.')
        if si:
            if si.unit_id and si.unit_id != item.unit_id and not units_are_compatible(item.unit, si.unit):
                raise VoucherValidationError(
                    f'قلم «{item}»: واحد قلم با واحدِ موجودیِ انبار مطابقت ندارد.')
        elif (
            item.product
            and item.product.unit_id
            and item.product.unit_id != item.unit_id
            and not units_are_compatible(item.unit, item.product.unit)
        ):
            raise VoucherValidationError(
                f'قلم «{item}»: واحد قلم با واحدِ اصلیِ محصول مطابقت ندارد.')

        # ── مقدار (همهٔ مقادیر اعشاری؛ هیچ truncation‌ای) ──
        base = item.base_quantity
        if v.voucher_type == 'adjustment':
            if base == 0:
                raise VoucherValidationError(f'قلم «{item}»: مقدار تعدیل نباید صفر باشد.')
            # علامتِ خودِ مقدارِ پایه جهت تعدیل است: مثبت = افزایش، منفی = کاهش
        elif base <= 0:
            raise VoucherValidationError(f'قلم «{item}»: مقدار باید مثبت باشد.')

        # ── حرکات ──
        vt = v.voucher_type
        if vt == 'receipt':
            moves = [(v.destination_warehouse, sign * base)]
        elif vt == 'issue':
            moves = [(v.source_warehouse, -sign * base)]
        elif vt == 'return':
            moves = [(v.source_warehouse, sign * base)]
        elif vt == 'sale':
            moves = [(v.source_warehouse, -sign * base)]
        elif vt == 'waste':
            moves = [(v.source_warehouse, -sign * base)]
        elif vt == 'transfer':
            moves = [(v.source_warehouse, -sign * base), (v.destination_warehouse, sign * base)]
        elif vt == 'adjustment':
            moves = [(v.source_warehouse, sign * base)]
        elif vt == 'direct_delivery':
            # تحویل مستقیم: کالای تازه‌خرید از انبارِ مقصد (محل عبور) می‌گذرد —
            # ورودِ کامل و بلافاصله خروجِ کامل به بخشِ گیرنده؛ خالصِ صفر روی انبار.
            moves = [(v.destination_warehouse, sign * base),
                     (v.destination_warehouse, -sign * base)]
        else:
            raise VoucherValidationError(f'نوع حوالهٔ «{vt}» شناخته‌شده نیست.')

        for wh, delta in moves:
            if wh is None:
                raise VoucherValidationError(
                    f'قلم «{item}»: انبارِ حرکتِ «{v.get_voucher_type_display()}» تعریف نشده است.')
            if wh.cafe_id != cafe_id:
                raise VoucherValidationError(f'انبار «{wh.name}» متعلق به کافهٔ دیگری است.')
            # موجودیِ صریح قلم = «الان کجاست» → فقط سمتِ مبدأ؛ سمتِ مقصدِ انتقال
            # همیشه با محصول/برند در انبارِ مقصد یافت می‌شود.
            allow_explicit = not (vt == 'transfer' and wh.id != v.source_warehouse_id)
            # سمتِ «ورود» (رسید/برگشتی/تحویل مستقیم) یا انباری که موجودی منفی
            # را مجاز کرده: اگر موجودی انباری ثبت نشده، نهایی‌سازی خودکار با مقدار
            # صفر می‌سازدش تا بدون نیاز به ورود اولیه بتوان حواله ثبت کرد.
            create_if_missing = (
                (delta > 0 and vt in ('receipt', 'return', 'direct_delivery'))
                or bool(wh.allow_negative_stock)
            )
            stock = _resolve_stock_item(item, wh, allow_explicit=allow_explicit,
                                        create_if_missing=create_if_missing)
            target_unit = stock.unit or (item.product.unit if item.product_id else None)
            effective_delta = delta
            if target_unit and target_unit.id != item.unit_id:
                if not units_are_compatible(item.unit, target_unit):
                    raise VoucherValidationError(
                        f'قلم «{item}»: واحد قلم با واحدِ موجودیِ انبار مطابقت ندارد.')
                converted_delta = convert_quantity(delta, item.unit, target_unit)
                if delta != 0 and (converted_delta is None or converted_delta == 0):
                    raise VoucherValidationError(
                        f'قلم «{item}»: مقدار پس از تبدیل واحد خیلی کوچک است.')
                effective_delta = converted_delta
            plans.append(_PlannedMovement(
                item=item, stock_item=stock, delta=effective_delta,
                tx_type=_tx_type_for(vt, effective_delta),
            ))

    return plans


def _tx_type_for(vt, delta):
    """نوع تراکنش انبار برای یک حرکت — بر اساس جهتِ واقعیِ حرکت.

    (حوالهٔ برگشتی جهتِ معکوس دارد؛ پس نوع تراکنش را از علامتِ دلتا می‌گیریم،
    نه از نوعِ حواله — «برگشتِ ورود» یعنی خروج و «برگشتِ خروج» یعنی ورود.)
    """
    if vt == 'adjustment':
        return 'adjustment'
    return 'in' if delta > 0 else 'out'


def _tx_description(v, movement):
    """توضیح فارسیِ تراکنش — با نام کالا و متن قلم"""
    item = movement.item
    name = (item.product.name if item.product_id else movement.stock_item.product.name)
    base = f'حوالهٔ {v.get_voucher_type_display()} #{v.voucher_number} - {name}'
    if item.description:
        base += f' ({item.description})'
    if v.reverses_id:
        base = 'برگشتِ ' + base
    return base


def finalize_voucher(voucher, finalized_by=None):
    """نهایی‌سازی یک حوالهٔ انبار — اتمیک، قفل‌دار، ایدمپوتنت.

    - نوع‌های روتین: از «ثبت‌شده» (یا در صورت طیِ تأیید «تأییدشده») پذیرفته می‌شوند.
    - تعدیل و حواله‌های «نیازمند تأیید»: فقط از «تأییدشده» (با approver و approved_at).
    - همهٔ اعتبارسنجی‌ها پیش از اولین نوشتن؛ سپس اعمال و ثبت ردیف‌های تراکنش و
      به‌روزرسانی وضعیت حواله — همگی در یک transaction.atomic().
    - اگر حواله برگشتی باشد (reverses مشخص شده)، اثر معکوسِ حوالهٔ اصلی اعمال و
      حوالهٔ اصلی به «برگشت‌خورده» می‌رود.
    """
    if voucher.pk is None:
        raise VoucherValidationError('حوالهٔ ذخیره‌نشده قابل نهایی‌سازی نیست.')

    with transaction.atomic():
        v = (WarehouseVoucher.objects.select_for_update(of=('self',))
             .select_related('cafe', 'source_warehouse', 'destination_warehouse', 'reverses')
             .get(pk=voucher.pk))

        # ── ایدمپوتنسی: نهایی‌سازیِ دوباره = بدون اثر ──
        if v.status == 'finalized':
            return FinalizeResult(v, applied=False, is_reversal=bool(v.reverses_id))

        # ── وضعیت مجاز ──
        approval_required = (
            v.voucher_type in WarehouseVoucher.APPROVAL_REQUIRED_TYPES or v.requires_approval
        )
        if approval_required:
            if v.status != 'approved' or not (v.approver_id and v.approved_at):
                raise VoucherStateError(
                    'این حواله نیازمند تأیید است و باید پیش از نهایی‌سازی «تأییدشده» باشد '
                    '(با تأییدکننده و تاریخ تأیید).')
        elif v.status not in ('submitted', 'approved'):
            raise VoucherStateError(
                'فقط حوالهٔ «ثبت‌شده» (یا در صورت طیِ تأیید «تأییدشده») قابل نهایی‌سازی است.')

        # ── حوالهٔ برگشتی: حوالهٔ اصلی را قفل و اعتبارسنجی کن ──
        original = None
        if v.reverses_id:
            original = (WarehouseVoucher.objects.select_for_update(of=('self',))
                        .select_related('cafe').get(pk=v.reverses_id))
            if v.cafe_id != original.cafe_id:
                raise VoucherValidationError('حوالهٔ برگشتی باید متعلق به همان کافهٔ حوالهٔ اصلی باشد.')
            if v.voucher_type != original.voucher_type:
                raise VoucherValidationError('حوالهٔ برگشتی باید همان نوعِ حوالهٔ اصلی باشد.')
            if original.status != 'finalized':
                raise VoucherStateError('فقط حوالهٔ «نهایی‌شده» قابل برگشت است.')
            if original.reversed_at or original.status == 'reversed':
                raise VoucherStateError('این حواله قبلاً برگشت خورده است.')

        # ── ساختار سند (قواعد انبار مبدأ/مقصد مدل) و برنامهٔ حرکات (اعتبارسنجی کامل) ──
        try:
            v.full_clean()
        except ValidationError as exc:
            raise VoucherValidationError(f'سند ناسازگار است: {exc}') from exc
        plans = _plan_movements(v)

        # ── قفلِ قلم‌های موجودی و جمعِ خالص هر قلم ──
        net: dict[int, Decimal] = {}
        for p in plans:
            net[p.stock_item_id] = net.get(p.stock_item_id, Decimal('0')) + p.delta
        locked = {
            si.id: si
            for si in StockItem.objects.select_for_update(of=('self',))
            .select_related('product', 'warehouse')
            .filter(id__in=sorted(net.keys()))
            .order_by('id')
        }
        if len(locked) != len(net):
            raise VoucherValidationError('برخی موجودی‌های انبارِ این حواله یافت نشدند.')

        # ── کفایت موجودی (پیش از هر نوشتن؛ تحت قلم) ──
        for si_id, d in net.items():
            if d < 0:
                si = locked[si_id]
                allow_negative = (
                    v.voucher_type in ALLOW_NEGATIVE_STOCK
                    or bool(si.warehouse and si.warehouse.allow_negative_stock)
                )
                if not allow_negative and si.quantity < -d:
                    raise InsufficientStockError(
                        f'موجودی «{si.product.name}» در انبار «{si.warehouse.name}» کافی نیست '
                        f'(نیاز: {-d}، موجودی: {si.quantity}).')

        # ── اعمال دلتاها و ثبت ردیف‌های تغییرناپذیر تراکنش ──
        running = {si_id: si.quantity for si_id, si in locked.items()}
        txs = []
        # تحویل مستقیم هر دو حرکت را روی یک موجودی دارد (+ و سپس −): «ورود» باید
        # اول اعمال شود تا از موجودیِ صفر هم قابل‌اجرا باشد (برای اصلی و برگشتی یکسان)
        ordered = sorted(plans, key=lambda p: (p.stock_item_id, p.delta < 0))
        for p in ordered:
            si_locked = locked[p.stock_item_id]
            allow_negative = (
                v.voucher_type in ALLOW_NEGATIVE_STOCK
                or bool(si_locked.warehouse and si_locked.warehouse.allow_negative_stock)
            )
            ok, _prev, _new = _change_stock_quantity(
                p.stock_item_id, p.delta, allow_negative=allow_negative,
            )
            if not ok:
                # آخرین نگهبان؛ پس از اعتبارسنجی زیر قلم نباید رخ دهد
                raise InsufficientStockError(
                    f'موجودی «{p.stock_item.product.name}» کافی نیست.')
            prev = running[p.stock_item_id]
            new = prev + p.delta
            running[p.stock_item_id] = new
            tx = StockTransaction.objects.create(
                stock_item_id=p.stock_item_id,
                transaction_type=p.tx_type,
                quantity=abs(p.delta),
                unit_id=si_locked.unit_id or p.item.unit_id,
                reference_type='warehouse_voucher',
                reference_id=v.id,
                voucher=v,
                description=_tx_description(v, p),
                created_by=finalized_by or v.approver or v.created_by,
                previous_quantity=prev,
                new_quantity=new,
            )
            txs.append(tx)

        # ── وضعیت سند ──
        now = timezone.now()
        v.status = 'finalized'
        v.finalized_at = now
        v.save(update_fields=['status', 'finalized_at', 'updated_at'])

        if original:
            original.status = 'reversed'
            original.reversed_at = now
            original.save(update_fields=['status', 'reversed_at', 'updated_at'])

        logger.info(
            'حوالهٔ %s #%s نهایی شد (%d قلم، %d تراکنش)',
            v.get_voucher_type_display(), v.voucher_number, len(plans), len(txs),
        )
        return FinalizeResult(v, applied=True, stock_transactions=tuple(txs),
                              is_reversal=bool(v.reverses_id))


_APPROVER_ROLES = frozenset({'manager', 'admin', 'ceo'})


def reverse_voucher(voucher, created_by=None, description=None):
    """برگشت یک حوالهٔ «نهایی‌شده» — اتمیک و قفل‌دار."""
    with transaction.atomic():
        original = (WarehouseVoucher.objects.select_for_update(of=('self',))
                    .select_related('cafe').get(pk=voucher.pk))
        if original.reverses_id:
            raise VoucherStateError(
                'حوالهٔ برگشتی خودش قابل برگشت نیست — حوالهٔ اصلی را برگشت بزنید.')
        if original.status != 'finalized':
            raise VoucherStateError('فقط حوالهٔ «نهایی‌شده» قابل برگشت است.')
        if original.reversed_at or original.status == 'reversed':
            raise VoucherStateError('این حواله قبلاً برگشت خورده است.')

        approval_required = (
            original.voucher_type in WarehouseVoucher.APPROVAL_REQUIRED_TYPES
            or original.requires_approval
        )
        if approval_required:
            if created_by is None:
                raise VoucherStateError(
                    'برای برگشت حوالهٔ نیازمند تأیید، کاربر تأییدکننده الزامی است.')
            has_authority = bool(
                getattr(created_by, 'is_superuser', False)
                or getattr(created_by, 'role', None) in _APPROVER_ROLES
                or getattr(created_by, 'secondary_role', None) in _APPROVER_ROLES
                or (original.approver_id is not None and getattr(created_by, 'pk', None) == original.approver_id)
            )
            if not has_authority:
                raise VoucherStateError(
                    'فقط مدیر، ادمین یا مدیرعامل مجاز به تأیید خودکار برگشت این حواله است.')

        reversal = WarehouseVoucher(
            cafe=original.cafe,
            voucher_type=original.voucher_type,
            status='approved' if approval_required else 'submitted',
            voucher_number=_reversal_number(original.cafe_id, original.voucher_number),
            source_warehouse=original.source_warehouse,
            destination_warehouse=original.destination_warehouse,
            department=original.department,
            description=description or f'برگشتِ حوالهٔ #{original.voucher_number}',
            created_by=created_by or original.created_by,
            reverses=original,
            requires_approval=original.requires_approval,
        )
        if approval_required:
            reversal.approver = created_by
            reversal.approved_at = timezone.now()
        last_exc = None
        for attempt in range(5):
            if attempt > 0:
                reversal.voucher_number = _reversal_number(original.cafe_id, original.voucher_number)
            try:
                with transaction.atomic():
                    reversal.save()
                break
            except IntegrityError as exc:
                last_exc = exc
        else:
            raise last_exc

        for item in original.items.all():
            WarehouseVoucherItem.objects.create(
                voucher=reversal,
                product=item.product,
                stock_item=item.stock_item,
                unit=item.unit,
                base_quantity=item.base_quantity,
                unit_price=item.unit_price,
                description=item.description,
            )

        # نهایی‌سازیِ حوالهٔ آینه‌ای — داخل همان تراکنش؛ اصلی را «برگشت‌خورده» می‌کند
        return finalize_voucher(reversal, finalized_by=created_by)


def edit_finalized_voucher(
    voucher,
    *,
    source_warehouse,
    destination_warehouse,
    department,
    date,
    description,
    lines,
    edited_by=None,
    edit_reason='',
):
    """ویرایش مستقیم حوالهٔ «نهایی‌شده» با اعمال اتمیک مابه‌التفاوت موجودی.

    - شمارهٔ حواله ثابت می‌ماند و سند درجا به‌روزرسانی می‌شود.
    - اثر خالص قبلی و جدید روی هر موجودی انبار محاسبه و فقط مابه‌التفاوت (دلتا)
      روی StockItem اعمال می‌شود.
    - هیچ StockTransaction قبلی حذف یا دستکاری نمی‌شود؛ برای هر موجودیِ دارای
      تغییر، یک ردیف تغییرناپذیر جدید با reference_type='warehouse_voucher_edit'
      ثبت می‌گردد.
    - اگر تغییر فقط در تاریخ/توضیحات/قیمت واحد باشد (مابه‌التفاوت صفر)،
      موجودی انبار و تراکنش‌ها دست‌نخورده می‌مانند.
    - در صورت عدم کفایت موجودی یا خطای اعتبارسنجی، کل تراکنش برمی‌گردد (rollback).
    """
    if voucher.pk is None:
        raise VoucherValidationError('حوالهٔ ذخیره‌نشده قابل ویرایش نیست.')
    if not lines:
        raise VoucherValidationError('حوالهٔ بدون قلم قابل ذخیره نیست.')

    with transaction.atomic():
        v = (
            WarehouseVoucher.objects.select_for_update(of=('self',))
            .select_related('cafe', 'source_warehouse', 'destination_warehouse', 'department', 'reverses')
            .get(pk=voucher.pk)
        )
        if v.reverses_id:
            raise VoucherStateError('حوالهٔ برگشتی قابل ویرایش نیست.')
        if v.status != 'finalized' or v.reversed_at:
            raise VoucherStateError('فقط حوالهٔ «نهایی‌شده» و برگشت‌نخورده قابل ویرایش است.')

        # ── اثر خالص قبلی روی هر StockItem ──
        old_plans = _plan_movements(v)
        old_net: dict[int, Decimal] = {}
        stock_units: dict[int, int] = {}
        for p in old_plans:
            old_net[p.stock_item_id] = old_net.get(p.stock_item_id, Decimal('0')) + p.delta
            if p.item.unit_id:
                stock_units[p.stock_item_id] = p.item.unit_id

        # ── اعمال مقادیر جدید روی سند و اقلام (داخل تراکنش اتمیک) ──
        v.source_warehouse = source_warehouse
        v.destination_warehouse = destination_warehouse
        v.department = department
        v.date = date
        v.description = description
        try:
            v.full_clean(
                exclude=['voucher_number', 'status', 'created_by', 'approver', 'approved_at']
            )
        except ValidationError as exc:
            raise VoucherValidationError(f'سند ناسازگار است: {exc}') from exc
        v.save()

        v.items.all().delete()
        for line in lines:
            WarehouseVoucherItem.objects.create(voucher=v, **line)

        # ── اثر خالص جدید روی هر StockItem ──
        new_plans = _plan_movements(v)
        new_net: dict[int, Decimal] = {}
        for p in new_plans:
            new_net[p.stock_item_id] = new_net.get(p.stock_item_id, Decimal('0')) + p.delta
            if p.item.unit_id:
                stock_units[p.stock_item_id] = p.item.unit_id

        # ── مابه‌التفاوت خالص (جدید − قبلی) ──
        all_si_ids = sorted(set(old_net.keys()) | set(new_net.keys()))
        diff_net: dict[int, Decimal] = {}
        for si_id in all_si_ids:
            delta = new_net.get(si_id, Decimal('0')) - old_net.get(si_id, Decimal('0'))
            if delta != 0:
                diff_net[si_id] = delta

        txs = []
        if diff_net:
            locked = {
                si.id: si
                for si in StockItem.objects.select_for_update(of=('self',))
                .select_related('product', 'warehouse')
                .filter(id__in=sorted(diff_net.keys()))
                .order_by('id')
            }
            if len(locked) != len(diff_net):
                raise VoucherValidationError('برخی موجودی‌های انبارِ این حواله یافت نشدند.')

            # ── گارد کفایت موجودی پیش از هر تغییر ──
            for si_id, delta in diff_net.items():
                if delta < 0:
                    si = locked[si_id]
                    allow_negative = (
                        v.voucher_type in ALLOW_NEGATIVE_STOCK
                        or bool(si.warehouse and si.warehouse.allow_negative_stock)
                    )
                    if not allow_negative and si.quantity < -delta:
                        raise InsufficientStockError(
                            f'موجودی «{si.product.name}» در انبار «{si.warehouse.name}» برای اعمال این ویرایش کافی نیست '
                            f'(کاهش مورد نیاز: {-delta}، موجودی فعلی: {si.quantity}).'
                        )

            reason_clean = (edit_reason or '').strip()
            reason_suffix = f' — دلیل: {reason_clean}' if reason_clean else ''
            for si_id in sorted(diff_net.keys()):
                delta = diff_net[si_id]
                si_locked = locked[si_id]
                allow_negative = (
                    v.voucher_type in ALLOW_NEGATIVE_STOCK
                    or bool(si_locked.warehouse and si_locked.warehouse.allow_negative_stock)
                )
                ok, prev_qty, new_qty = _change_stock_quantity(
                    si_id, delta, allow_negative=allow_negative,
                )
                if not ok:
                    raise InsufficientStockError(
                        f'موجودی «{si_locked.product.name}» برای اعمال این ویرایش کافی نیست.'
                    )
                desc = (
                    f'اصلاح (ویرایش) حوالهٔ {v.get_voucher_type_display()} #{v.voucher_number} '
                    f'- {si_locked.product.name}{reason_suffix}'
                )
                tx = StockTransaction.objects.create(
                    stock_item_id=si_id,
                    transaction_type=_tx_type_for(v.voucher_type, delta),
                    quantity=abs(delta),
                    unit_id=stock_units.get(si_id) or si_locked.unit_id,
                    reference_type='warehouse_voucher_edit',
                    reference_id=v.id,
                    voucher=v,
                    description=desc,
                    created_by=edited_by or v.created_by,
                    previous_quantity=prev_qty,
                    new_quantity=new_qty,
                )
                txs.append(tx)

        logger.info(
            'حوالهٔ نهایی‌شدهٔ %s #%s ویرایش شد (%d قلم جدید، %d تراکنش اصلاحی)',
            v.get_voucher_type_display(), v.voucher_number, len(lines), len(txs),
        )
        return EditResult(
            voucher=v,
            stock_transactions=tuple(txs),
            changed_stock=bool(txs),
        )


_Q2 = Decimal('0.01')
_Q4 = Decimal('0.0001')


def _scale_decimal_fields(obj, specs):
    """Scale decimal attributes on ``obj`` according to ``(field_name, factor, quant)``."""
    changed = []
    for field_name, factor, quant in specs:
        if factor == Decimal('1'):
            continue
        val = getattr(obj, field_name, None)
        if val is None:
            continue
        setattr(obj, field_name, (Decimal(str(val)) * factor).quantize(quant, rounding=ROUND_HALF_UP))
        changed.append(field_name)
    return changed


def sync_product_unit_on_inventory(product, *, old_unit=None, new_unit=None, models_map=None):
    """همگام‌سازی واحد و مقادیرِ تمام سوابق قبلی انبار/حواله هنگام تغییر واحد محصول.

    - موجودی‌های انبار (`StockItem`)، اقلام حواله‌ها (`WarehouseVoucherItem`)،
      تراکنش‌های حرکت موجودی (`StockTransaction`) و اقلام تامین انبار (`StockRequestItem`)
      مربوط به همین محصول و همین کافه به‌روز می‌شوند.
    - برای واحدهای هم‌خانواده (کیلوگرم ↔ گرم و لیتر ↔ میل)، مقادیر نیز
      به صورت خودکار ضرب/تقسیم بر ۱۰۰۰ می‌شوند (و قیمت واحدِ اقلام حواله برعکس).
    - برای واحدهای غیرهم‌خانواده (مثل عدد ↔ بسته)، فقط واحد تغییر می‌کند و مقادیر
      دست‌نخورده می‌مانند.
    """
    target_unit = new_unit or getattr(product, 'unit', None)
    if product is None or product.pk is None or target_unit is None:
        return {'stock_items': 0, 'voucher_items': 0, 'transactions': 0, 'stock_request_items': 0}

    m_stock_item = (models_map or {}).get('StockItem', StockItem)
    m_voucher_item = (models_map or {}).get('WarehouseVoucherItem', WarehouseVoucherItem)
    m_tx = (models_map or {}).get('StockTransaction', StockTransaction)
    m_req_item = (models_map or {}).get('StockRequestItem', StockRequestItem)

    cafe_id = product.cafe_id
    counts = {'stock_items': 0, 'voucher_items': 0, 'transactions': 0, 'stock_request_items': 0}

    with transaction.atomic():
        stock_qs = m_stock_item.objects.select_for_update().select_related('unit').filter(product=product)
        if cafe_id is not None:
            stock_qs = stock_qs.filter(Q(warehouse__cafe_id=cafe_id) | Q(warehouse__isnull=True))
        stock_items = list(stock_qs.order_by('id'))

        stock_old_units = {si.id: si.unit for si in stock_items}

        for si in stock_items:
            if si.unit_id == target_unit.id:
                continue
            qty_factor, _ = unit_conversion_factor(si.unit or old_unit, target_unit)
            si.unit = target_unit
            update_fields = ['unit', 'last_updated']
            specs = [('quantity', qty_factor, _Q4)]
            if si.min_quantity:
                specs.append(('min_quantity', qty_factor, _Q2))
            update_fields.extend(_scale_decimal_fields(si, specs))
            si.save(update_fields=update_fields)
            counts['stock_items'] += 1

        vi_qs = (
            m_voucher_item.objects.select_for_update()
            .select_related('unit')
            .filter(Q(product=product) | Q(stock_item__product=product))
        )
        if cafe_id is not None:
            vi_qs = vi_qs.filter(voucher__cafe_id=cafe_id)
        for vi in vi_qs.order_by('id'):
            if vi.unit_id == target_unit.id:
                continue
            from_unit = vi.unit or stock_old_units.get(vi.stock_item_id) or old_unit
            qty_factor, price_factor = unit_conversion_factor(from_unit, target_unit)
            vi.unit = target_unit
            update_fields = ['unit']
            specs = [('base_quantity', qty_factor, _Q4)]
            if vi.unit_price:
                specs.append(('unit_price', price_factor, _Q2))
            update_fields.extend(_scale_decimal_fields(vi, specs))
            vi.save(update_fields=update_fields)
            counts['voucher_items'] += 1

        tx_qs = (
            m_tx.objects.select_for_update()
            .select_related('unit')
            .filter(stock_item__product=product)
        )
        if cafe_id is not None:
            tx_qs = tx_qs.filter(Q(stock_item__warehouse__cafe_id=cafe_id) | Q(stock_item__warehouse__isnull=True))
        for tx in tx_qs.order_by('id'):
            if tx.unit_id == target_unit.id:
                continue
            from_unit = tx.unit or stock_old_units.get(tx.stock_item_id) or old_unit
            qty_factor, _ = unit_conversion_factor(from_unit, target_unit)
            tx.unit = target_unit
            update_fields = ['unit'] + _scale_decimal_fields(tx, [
                ('quantity', qty_factor, _Q4),
                ('previous_quantity', qty_factor, _Q4),
                ('new_quantity', qty_factor, _Q4),
            ])
            tx.save(update_fields=update_fields)
            counts['transactions'] += 1

        sri_qs = (
            m_req_item.objects.select_for_update()
            .select_related('unit')
            .filter(stock_item__product=product)
        )
        if cafe_id is not None:
            sri_qs = sri_qs.filter(Q(stock_item__warehouse__cafe_id=cafe_id) | Q(stock_item__warehouse__isnull=True))
        for sri in sri_qs.order_by('id'):
            if sri.unit_id == target_unit.id:
                continue
            from_unit = sri.unit or stock_old_units.get(sri.stock_item_id) or old_unit
            qty_factor, _ = unit_conversion_factor(from_unit, target_unit)
            sri.unit = target_unit
            update_fields = ['unit'] + _scale_decimal_fields(sri, [('quantity', qty_factor, _Q2)])
            sri.save(update_fields=update_fields)
            counts['stock_request_items'] += 1

    total = sum(counts.values())
    if total:
        logger.info(
            'واحد سوابق محصول «%s» (#%s) به «%s» همگام شد: %s',
            product.name, product.pk, target_unit.name, counts,
        )
    return counts


def sync_all_desynced_product_units(*, models_map=None):
    """همگام‌سازی یکجای تمام محصولاتی که واحدشان قبلاً تغییر کرده ولی سوابق انبار/حواله ناهماهنگ مانده‌اند."""
    m_product = (models_map or {}).get('Product', Product)
    m_stock_item = (models_map or {}).get('StockItem', StockItem)
    m_voucher_item = (models_map or {}).get('WarehouseVoucherItem', WarehouseVoucherItem)
    m_tx = (models_map or {}).get('StockTransaction', StockTransaction)
    m_req_item = (models_map or {}).get('StockRequestItem', StockRequestItem)

    mismatch_pids = set(
        m_stock_item.objects.filter(product__unit_id__isnull=False)
        .filter(Q(unit_id__isnull=True) | ~Q(unit_id=models.F('product__unit_id')))
        .values_list('product_id', flat=True)
    )
    mismatch_pids.update(
        m_voucher_item.objects.filter(product__unit_id__isnull=False)
        .filter(Q(unit_id__isnull=True) | ~Q(unit_id=models.F('product__unit_id')))
        .values_list('product_id', flat=True)
    )
    mismatch_pids.update(
        m_voucher_item.objects.filter(product_id__isnull=True, stock_item__product__unit_id__isnull=False)
        .filter(Q(unit_id__isnull=True) | ~Q(unit_id=models.F('stock_item__product__unit_id')))
        .values_list('stock_item__product_id', flat=True)
    )
    mismatch_pids.update(
        m_tx.objects.filter(stock_item__product__unit_id__isnull=False)
        .filter(Q(unit_id__isnull=True) | ~Q(unit_id=models.F('stock_item__product__unit_id')))
        .values_list('stock_item__product_id', flat=True)
    )
    mismatch_pids.update(
        m_req_item.objects.filter(stock_item__product__unit_id__isnull=False)
        .filter(Q(unit_id__isnull=True) | ~Q(unit_id=models.F('stock_item__product__unit_id')))
        .values_list('stock_item__product_id', flat=True)
    )
    mismatch_pids.discard(None)

    totals = {'products': 0, 'stock_items': 0, 'voucher_items': 0, 'transactions': 0, 'stock_request_items': 0}
    if not mismatch_pids:
        return totals

    for product in m_product.objects.select_related('unit').filter(id__in=sorted(mismatch_pids)).order_by('id'):
        res = sync_product_unit_on_inventory(product, new_unit=product.unit, models_map=models_map)
        if sum(res.values()):
            totals['products'] += 1
            for k, v in res.items():
                totals[k] += v
    return totals
