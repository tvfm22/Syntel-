"""
Consumption Control & Inventory Reconciliation Models.
مدل‌های کنترل مصرف، شمارش دوره‌ای سکشن‌ها (مواد اولیه و نیمه‌آماده) و انبارگردانی اختیاری انبارها.
"""
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Q

from .cogs import KukerItem


class ReconciliationPeriod(models.Model):
    """دورهٔ کنترل مصرف و هدررفت برای یک کافه."""

    STATUS_DRAFT = 'draft'
    STATUS_FINALIZED = 'finalized'
    STATUS_CHOICES = [
        (STATUS_DRAFT, 'پیش‌نویس'),
        (STATUS_FINALIZED, 'نهایی‌شده'),
    ]

    cafe = models.ForeignKey(
        'Cafe',
        on_delete=models.CASCADE,
        related_name='reconciliation_periods',
        verbose_name='کافه',
    )
    title = models.CharField(max_length=150, verbose_name='عنوان دوره')
    period_start = models.DateField(verbose_name='تاریخ شروع')
    period_end = models.DateField(verbose_name='تاریخ پایان')
    cogs_report = models.ForeignKey(
        'CogsReport',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='reconciliation_periods',
        verbose_name='گزارش فروش منو (COGS)',
    )
    previous_period = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='next_periods',
        verbose_name='دوره قبلی',
    )
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_DRAFT,
        verbose_name='وضعیت',
    )
    notes = models.TextField(blank=True, default='', verbose_name='یادداشت‌ها')
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_reconciliation_periods',
        verbose_name='ایجادکننده',
    )
    finalized_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='finalized_reconciliation_periods',
        verbose_name='نهایی‌کننده',
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name='تاریخ ایجاد')
    updated_at = models.DateTimeField(auto_now=True, verbose_name='آخرین بروزرسانی')
    finalized_at = models.DateTimeField(null=True, blank=True, verbose_name='تاریخ نهایی‌سازی')

    class Meta:
        verbose_name = 'دوره کنترل مصرف'
        verbose_name_plural = 'دوره‌های کنترل مصرف'
        ordering = ['-period_end', '-id']
        indexes = [
            models.Index(fields=['cafe', '-period_end']),
            models.Index(fields=['cafe', 'status']),
        ]
        constraints = [
            models.CheckConstraint(
                check=Q(period_end__gte=F('period_start')),
                name='chk_reconcil_period_end_gte_start',
            ),
        ]

    def clean(self):
        super().clean()
        if self.period_start and self.period_end and self.period_end < self.period_start:
            raise ValidationError({'period_end': 'تاریخ پایان دوره نمی‌تواند قبل از تاریخ شروع باشد.'})
        if self.cogs_report_id and self.cafe_id and self.cogs_report.cafe_id != self.cafe_id:
            raise ValidationError({'cogs_report': 'گزارش COGS انتخاب‌شده باید متعلق به همان کافه باشد.'})
        if self.previous_period_id:
            if self.pk and self.previous_period_id == self.pk:
                raise ValidationError({'previous_period': 'دوره نمی‌تواند به خودش به عنوان دوره قبلی ارجاع دهد.'})
            if self.cafe_id and self.previous_period.cafe_id != self.cafe_id:
                raise ValidationError({'previous_period': 'دوره قبلی باید متعلق به همان کافه باشد.'})

    def __str__(self):
        return f'{self.title} ({self.period_start} تا {self.period_end})'


class PeriodInventoryCount(models.Model):
    """شمارش موجودی اول یا آخر دوره برای یک سکشن (کالای خام یا نیمه‌آماده) یا انبار (کالای خام)."""

    PHASE_OPENING = 'opening'
    PHASE_CLOSING = 'closing'
    PHASE_CHOICES = [
        (PHASE_OPENING, 'موجودی اول دوره'),
        (PHASE_CLOSING, 'موجودی آخر دوره'),
    ]

    SCOPE_SECTION = 'section'
    SCOPE_WAREHOUSE = 'warehouse'
    SCOPE_CHOICES = [
        (SCOPE_SECTION, 'سکشن'),
        (SCOPE_WAREHOUSE, 'انبار'),
    ]

    SOURCE_MANUAL = 'manual'
    SOURCE_CARRIED = 'carried_over'
    SOURCE_CHOICES = [
        (SOURCE_MANUAL, 'ثبت دستی'),
        (SOURCE_CARRIED, 'انتقال از دوره قبل'),
    ]

    period = models.ForeignKey(
        ReconciliationPeriod,
        on_delete=models.CASCADE,
        related_name='counts',
        verbose_name='دوره کنترل',
    )
    phase = models.CharField(max_length=20, choices=PHASE_CHOICES, verbose_name='مرحله')
    scope = models.CharField(max_length=20, choices=SCOPE_CHOICES, verbose_name='دامنه')
    department = models.ForeignKey(
        'Department',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='period_inventory_counts',
        verbose_name='سکشن',
    )
    warehouse = models.ForeignKey(
        'Warehouse',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='period_inventory_counts',
        verbose_name='انبار',
    )
    product = models.ForeignKey(
        'Product',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='period_inventory_counts',
        verbose_name='کالای خام',
    )
    prep_item = models.ForeignKey(
        'KukerItem',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='period_inventory_counts',
        verbose_name='آیتم نیمه‌آماده',
    )
    quantity = models.DecimalField(
        max_digits=14,
        decimal_places=4,
        default=Decimal('0'),
        verbose_name='مقدار',
    )
    unit = models.CharField(max_length=30, blank=True, default='', verbose_name='واحد')
    source = models.CharField(
        max_length=20,
        choices=SOURCE_CHOICES,
        default=SOURCE_MANUAL,
        verbose_name='منبع',
    )
    counted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='period_inventory_counts',
        verbose_name='شمارشگر',
    )
    counted_at = models.DateTimeField(auto_now=True, verbose_name='زمان ثبت')
    notes = models.TextField(blank=True, default='', verbose_name='یادداشت')

    class Meta:
        verbose_name = 'شمارش موجودی دوره'
        verbose_name_plural = 'شمارش‌های موجودی دوره'
        indexes = [
            models.Index(fields=['period', 'phase', 'scope']),
            models.Index(fields=['period', 'department']),
            models.Index(fields=['period', 'warehouse']),
        ]
        constraints = [
            models.CheckConstraint(
                check=(
                    (Q(product__isnull=False) & Q(prep_item__isnull=True))
                    | (Q(product__isnull=True) & Q(prep_item__isnull=False))
                ),
                name='chk_period_inv_count_item_xor',
            ),
            models.CheckConstraint(
                check=(
                    (Q(scope='section') & Q(department__isnull=False) & Q(warehouse__isnull=True))
                    | (
                        Q(scope='warehouse')
                        & Q(warehouse__isnull=False)
                        & Q(department__isnull=True)
                        & Q(prep_item__isnull=True)
                    )
                ),
                name='chk_period_inv_count_scope_target',
            ),
            models.CheckConstraint(
                check=Q(quantity__gte=Decimal('0')),
                name='chk_period_inv_count_qty_non_negative',
            ),
            models.UniqueConstraint(
                fields=['period', 'phase', 'scope', 'department', 'product'],
                condition=Q(scope='section', product__isnull=False),
                name='uniq_period_count_section_product',
            ),
            models.UniqueConstraint(
                fields=['period', 'phase', 'scope', 'department', 'prep_item'],
                condition=Q(scope='section', prep_item__isnull=False),
                name='uniq_period_count_section_prep',
            ),
            models.UniqueConstraint(
                fields=['period', 'phase', 'scope', 'warehouse', 'product'],
                condition=Q(scope='warehouse', product__isnull=False),
                name='uniq_period_count_warehouse_product',
            ),
        ]

    def clean(self):
        super().clean()
        has_product = bool(self.product_id)
        has_prep = bool(self.prep_item_id)
        if has_product == has_prep:
            raise ValidationError('دقیقاً یکی از کالای خام یا آیتم نیمه‌آماده باید انتخاب شود.')

        if self.scope == self.SCOPE_SECTION:
            if not self.department_id:
                raise ValidationError({'department': 'برای شمارش سکشن، انتخاب سکشن الزامی است.'})
            if self.warehouse_id:
                raise ValidationError({'warehouse': 'در شمارش سکشن نباید انبار انتخاب شود.'})
        elif self.scope == self.SCOPE_WAREHOUSE:
            if not self.warehouse_id:
                raise ValidationError({'warehouse': 'برای شمارش انبار، انتخاب انبار الزامی است.'})
            if self.department_id:
                raise ValidationError({'department': 'در شمارش انبار نباید سکشن انتخاب شود.'})
            if self.prep_item_id:
                raise ValidationError({'prep_item': 'ثبت آیتم نیمه‌آماده برای انبار مجاز نیست.'})
        else:
            raise ValidationError({'scope': 'دامنه شمارش نامعتبر است.'})

        if self.prep_item_id and self.prep_item.kind != KukerItem.KIND_PREP:
            raise ValidationError({'prep_item': 'آیتم انتخاب‌شده باید از نوع نیمه‌آماده (prep) باشد.'})

        if self.quantity is not None and self.quantity < Decimal('0'):
            raise ValidationError({'quantity': 'مقدار شمارش نمی‌تواند منفی باشد.'})

        if self.period_id:
            cafe_id = self.period.cafe_id
            if self.department_id and self.department.cafe_id != cafe_id:
                raise ValidationError({'department': 'سکشن انتخاب‌شده باید متعلق به همان کافه باشد.'})
            if self.warehouse_id and self.warehouse.cafe_id != cafe_id:
                raise ValidationError({'warehouse': 'انبار انتخاب‌شده باید متعلق به همان کافه باشد.'})
            if self.product_id and self.product.cafe_id != cafe_id:
                raise ValidationError({'product': 'کالای انتخاب‌شده باید متعلق به همان کافه باشد.'})
            if self.prep_item_id and self.prep_item.cafe_id != cafe_id:
                raise ValidationError({'prep_item': 'آیتم نیمه‌آماده باید متعلق به همان کافه باشد.'})

    def __str__(self):
        target = self.department.name if self.department_id else (self.warehouse.name if self.warehouse_id else '—')
        item = self.product.name if self.product_id else (self.prep_item.name if self.prep_item_id else '—')
        return f'{self.get_phase_display()} | {target} | {item}: {self.quantity} {self.unit}'


class PeriodWarehouseAuditMode(models.Model):
    """تنظیم مبنای موجودی انبار در هر مرحله (موجودی سیستمی یا شمارش فیزیکی انبارگردانی)."""

    period = models.ForeignKey(
        ReconciliationPeriod,
        on_delete=models.CASCADE,
        related_name='warehouse_modes',
        verbose_name='دوره کنترل',
    )
    phase = models.CharField(
        max_length=20,
        choices=PeriodInventoryCount.PHASE_CHOICES,
        verbose_name='مرحله',
    )
    warehouse = models.ForeignKey(
        'Warehouse',
        on_delete=models.CASCADE,
        related_name='reconciliation_audit_modes',
        verbose_name='انبار',
    )
    use_physical_count = models.BooleanField(
        default=False,
        verbose_name='استفاده از شمارش فیزیکی',
    )
    adjustment_voucher = models.ForeignKey(
        'WarehouseVoucher',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='reconciliation_audit_modes',
        verbose_name='حواله تعدیل',
    )

    class Meta:
        verbose_name = 'وضعیت انبارگردانی دوره'
        verbose_name_plural = 'وضعیت‌های انبارگردانی دوره'
        unique_together = [['period', 'phase', 'warehouse']]

    def clean(self):
        super().clean()
        if self.period_id:
            cafe_id = self.period.cafe_id
            if self.warehouse_id and self.warehouse.cafe_id != cafe_id:
                raise ValidationError({'warehouse': 'انبار باید متعلق به همان کافه باشد.'})
            if self.adjustment_voucher_id and self.adjustment_voucher.cafe_id != cafe_id:
                raise ValidationError({'adjustment_voucher': 'حواله تعدیل باید متعلق به همان کافه باشد.'})

    def __str__(self):
        mode = 'فیزیکی' if self.use_physical_count else 'سیستمی'
        wh = self.warehouse.name if self.warehouse_id else '—'
        return f'{wh} ({self.get_phase_display()}): {mode}'
