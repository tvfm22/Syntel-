"""تست‌های همگام‌سازی واحد محصول با موجودی‌ها، حواله‌ها و تراکنش‌های قبلی."""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from purchases.models import (
    Cafe,
    Category,
    Product,
    PurchaseItem,
    PurchaseRequest,
    StockItem,
    StockRequest,
    StockRequestItem,
    StockTransaction,
    Unit,
    Warehouse,
    WarehouseVoucher,
)
from purchases.services.inventory import (
    reverse_voucher,
    sync_all_desynced_product_units,
    sync_product_unit_on_inventory,
)

User = get_user_model()


def _set_cafe_session(client, cafe):
    session = client.session
    session['selected_cafe_id'] = cafe.id
    session['selected_cafe_code'] = cafe.code
    session.save()


class ProductUnitSyncTests(TestCase):

    def setUp(self):
        self.client = Client()
        self.cafe = Cafe.objects.create(name='Main', code='main', is_active=True)
        self.other_cafe = Cafe.objects.create(name='Other', code='other', is_active=True)

        self.manager = User.objects.create_user(
            username='mgr_unit', password='testpass123', role='manager', cafe=self.cafe
        )
        self.store = User.objects.create_user(
            username='store_unit', password='testpass123', role='store', cafe=self.cafe
        )

        self.unit_kg = Unit.objects.create(name='کیلوگرم', symbol='kg', cafe=self.cafe)
        self.unit_gram = Unit.objects.create(name='گرم', symbol='g', cafe=self.cafe)
        self.unit_liter = Unit.objects.create(name='لیتر', symbol='L', cafe=self.cafe)
        self.unit_mil = Unit.objects.create(name='میل', symbol='ml', cafe=self.cafe)
        self.unit_piece = Unit.objects.create(name='عدد', symbol='pcs', cafe=self.cafe)
        self.unit_pack = Unit.objects.create(name='بسته', symbol='pkg', cafe=self.cafe)
        self.unit_other_kg = Unit.objects.create(name='کیلوگرم', symbol='kg', cafe=self.other_cafe)

        self.cat = Category.objects.create(name='مواد اولیه', cafe=self.cafe)
        self.wh = Warehouse.objects.create(
            cafe=self.cafe, code='WH1', name='انبار مرکزی', is_active=True
        )
        self.wh_other = Warehouse.objects.create(
            cafe=self.other_cafe, code='WHX', name='انبار دیگر', is_active=True
        )

        self.product = Product.objects.create(
            name='شکر قهوه‌ای',
            category=self.cat,
            unit=self.unit_kg,
            min_stock=1,
            cafe=self.cafe,
        )
        self.stock = StockItem.objects.create(
            product=self.product,
            warehouse=self.wh,
            quantity=Decimal('2.0000'),
            min_quantity=Decimal('1.00'),
            unit=self.unit_kg,
        )

        # محصول هم‌نام در کافه دیگر برای بررسی عدم تداخل
        self.other_product = Product.objects.create(
            name='شکر قهوه‌ای',
            unit=self.unit_other_kg,
            cafe=self.other_cafe,
        )
        self.other_stock = StockItem.objects.create(
            product=self.other_product,
            warehouse=self.wh_other,
            quantity=Decimal('7.0000'),
            unit=self.unit_other_kg,
        )

        _set_cafe_session(self.client, self.cafe)
        self.client.force_login(self.manager)

    def _url(self, name, **kwargs):
        return reverse(name, kwargs={'cafe_code': 'main', **kwargs})

    def _create_voucher(self, vtype, *, product=None, unit=None, qty='3', price='250000',
                        source=None, dest=None):
        data = {
            'action': 'submit',
            'product_id[]': [str((product or self.product).id)],
            'stock_item_id[]': [''],
            'unit_id[]': [str((unit or self.product.unit).id)],
            'base_quantity[]': [qty],
            'unit_price[]': [price],
            'item_description[]': ['آزمایش واحد'],
        }
        if source:
            data['source_warehouse'] = str(source.id)
        if dest:
            data['dest_warehouse'] = str(dest.id)
        return self.client.post(self._url('voucher_create', voucher_type=vtype), data=data)

    def _update_product_unit(self, new_unit, product=None):
        p = product or self.product
        return self.client.post(
            self._url('product_update', product_id=p.id),
            data={
                'name': p.name,
                'category': str(p.category_id or ''),
                'unit': str(new_unit.id),
                'min_stock': str(p.min_stock),
                'departments_present': '1',
                'usage_general': 'general',
                'is_active_present': '1',
                'is_active': 'on',
            },
        )

    def test_kg_to_gram_updates_stock_vouchers_transactions_and_enables_new_voucher(self):
        # ۱) ثبت حواله ورود ۳ کیلوگرم (موجودی: ۲ -> ۵ کیلو) و خروج ۱ کیلوگرم (۵ -> ۴ کیلو)
        r1 = self._create_voucher('receipt', dest=self.wh, qty='3', price='250000')
        self.assertEqual(r1.status_code, 302)
        v_in = WarehouseVoucher.objects.get(voucher_type='receipt')

        r2 = self._create_voucher('issue', source=self.wh, qty='1', price='250000')
        self.assertEqual(r2.status_code, 302)
        v_out = WarehouseVoucher.objects.get(voucher_type='issue')

        # رکورد StockRequestItem برای این کالا
        pr = PurchaseRequest.objects.create(user=self.store, cafe=self.cafe, status='purchased')
        pi = PurchaseItem.objects.create(
            request=pr, product=self.product, name=self.product.name,
            quantity=Decimal('1'), unit='کیلوگرم',
        )
        sr = StockRequest.objects.create(purchase_item=pi, requested_by=self.store, warehouse=self.wh)
        sri = StockRequestItem.objects.create(
            stock_request=sr, stock_item=self.stock, quantity=Decimal('1.50'), unit=self.unit_kg
        )

        # ۲) تغییر واحد محصول از کیلوگرم به گرم در ویرایش محصول
        r_upd = self._update_product_unit(self.unit_gram)
        self.assertEqual(r_upd.status_code, 302)

        self.product.refresh_from_db()
        self.assertEqual(self.product.unit_id, self.unit_gram.id)

        # موجودی انبار: ۴ کیلو -> ۴۰۰۰ گرم، حداقل موجودی: ۱ -> ۱۰۰۰
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.unit_id, self.unit_gram.id)
        self.assertEqual(self.stock.quantity, Decimal('4000.0000'))
        self.assertEqual(self.stock.min_quantity, Decimal('1000.00'))

        # اقلام حواله‌های قبلی: ۳ کیلو @ ۲۵۰٬۰۰۰ -> ۳۰۰۰ گرم @ ۲۵۰ (جمع ثابت = ۷۵۰٬۰۰۰)
        vi_in = v_in.items.first()
        self.assertEqual(vi_in.unit_id, self.unit_gram.id)
        self.assertEqual(vi_in.base_quantity, Decimal('3000.0000'))
        self.assertEqual(vi_in.unit_price, Decimal('250.00'))
        self.assertEqual(vi_in.total_price, Decimal('750000.000000'))

        vi_out = v_out.items.first()
        self.assertEqual(vi_out.unit_id, self.unit_gram.id)
        self.assertEqual(vi_out.base_quantity, Decimal('1000.0000'))

        # تراکنش‌های ورود و خروج قبلی
        tx_in = StockTransaction.objects.get(voucher=v_in)
        self.assertEqual(tx_in.unit_id, self.unit_gram.id)
        self.assertEqual(tx_in.quantity, Decimal('3000.0000'))
        self.assertEqual(tx_in.previous_quantity, Decimal('2000.0000'))
        self.assertEqual(tx_in.new_quantity, Decimal('5000.0000'))

        tx_out = StockTransaction.objects.get(voucher=v_out)
        self.assertEqual(tx_out.unit_id, self.unit_gram.id)
        self.assertEqual(tx_out.quantity, Decimal('1000.0000'))
        self.assertEqual(tx_out.previous_quantity, Decimal('5000.0000'))
        self.assertEqual(tx_out.new_quantity, Decimal('4000.0000'))

        # قلم درخواست انبار قبلی
        sri.refresh_from_db()
        self.assertEqual(sri.unit_id, self.unit_gram.id)
        self.assertEqual(sri.quantity, Decimal('1500.00'))

        # کافهٔ دیگر دست‌نخورده است
        self.other_stock.refresh_from_db()
        self.assertEqual(self.other_stock.unit_id, self.unit_other_kg.id)
        self.assertEqual(self.other_stock.quantity, Decimal('7.0000'))

        # ۳) ثبت حواله خروج جدید با واحد جدید (۵۰۰ گرم) بدون خطای عدم تطابق واحد
        r3 = self._create_voucher('issue', source=self.wh, qty='500', price='250')
        self.assertEqual(r3.status_code, 302)
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, Decimal('3500.0000'))

        # ۴) برگشت حوالهٔ خروج قدیمی (۱۰۰۰ گرم) هم بدون خطای واحد کار می‌کند
        reverse_voucher(v_out, created_by=self.manager, description='برگشت پس از تغییر واحد')
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, Decimal('4500.0000'))

    def test_gram_to_kg_and_liter_to_mil_conversions(self):
        # تبدیل برعکس: گرم -> کیلوگرم
        self._update_product_unit(self.unit_gram)
        self.product.refresh_from_db()
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, Decimal('2000.0000'))

        # ورود ۵۰۰ گرم (جمع ۲۵۰۰ گرم = ۲.۵ کیلوگرم)
        r = self._create_voucher('receipt', dest=self.wh, qty='500', price='200')
        self.assertEqual(r.status_code, 302)

        self._update_product_unit(self.unit_kg)
        self.product.refresh_from_db()
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.unit_id, self.unit_kg.id)
        self.assertEqual(self.stock.quantity, Decimal('2.5000'))
        self.assertEqual(self.stock.min_quantity, Decimal('1.00'))

        vi = WarehouseVoucher.objects.get(voucher_type='receipt').items.first()
        self.assertEqual(vi.unit_id, self.unit_kg.id)
        self.assertEqual(vi.base_quantity, Decimal('0.5000'))
        self.assertEqual(vi.unit_price, Decimal('200000.00'))

        # لیتر -> میل
        milk = Product.objects.create(
            name='شیر', category=self.cat, unit=self.unit_liter, min_stock=1, cafe=self.cafe
        )
        milk_stock = StockItem.objects.create(
            product=milk, warehouse=self.wh, quantity=Decimal('3.5000'),
            min_quantity=Decimal('1.00'), unit=self.unit_liter,
        )
        self._create_voucher('receipt', product=milk, unit=self.unit_liter, dest=self.wh, qty='1.5', price='80000')
        self._update_product_unit(self.unit_mil, product=milk)
        milk_stock.refresh_from_db()
        self.assertEqual(milk_stock.unit_id, self.unit_mil.id)
        self.assertEqual(milk_stock.quantity, Decimal('5000.0000'))

    def test_incompatible_units_preserve_quantities_and_update_unit(self):
        cup = Product.objects.create(
            name='لیوان کاغذی', category=self.cat, unit=self.unit_piece, min_stock=5, cafe=self.cafe
        )
        cup_stock = StockItem.objects.create(
            product=cup, warehouse=self.wh, quantity=Decimal('12.0000'),
            min_quantity=Decimal('5.00'), unit=self.unit_piece,
        )
        self._create_voucher('receipt', product=cup, unit=self.unit_piece, dest=self.wh, qty='8', price='5000')
        v = WarehouseVoucher.objects.get(items__product=cup)

        # عدد -> بسته: مقدار (۲۰) تغییر نمی‌کند، ولی واحد در همه جا «بسته» می‌شود
        r = self._update_product_unit(self.unit_pack, product=cup)
        self.assertEqual(r.status_code, 302)

        cup_stock.refresh_from_db()
        self.assertEqual(cup_stock.unit_id, self.unit_pack.id)
        self.assertEqual(cup_stock.quantity, Decimal('20.0000'))
        self.assertEqual(cup_stock.min_quantity, Decimal('5.00'))

        vi = v.items.first()
        self.assertEqual(vi.unit_id, self.unit_pack.id)
        self.assertEqual(vi.base_quantity, Decimal('8.0000'))
        self.assertEqual(vi.unit_price, Decimal('5000.00'))

        tx = StockTransaction.objects.get(voucher=v)
        self.assertEqual(tx.unit_id, self.unit_pack.id)
        self.assertEqual(tx.quantity, Decimal('8.0000'))

        # ثبت خروج با واحد جدید («بسته») باید بدون خطا انجام شود
        r2 = self._create_voucher('issue', product=cup, unit=self.unit_pack, source=self.wh, qty='3', price='5000')
        self.assertEqual(r2.status_code, 302)
        cup_stock.refresh_from_db()
        self.assertEqual(cup_stock.quantity, Decimal('17.0000'))

    def test_heals_already_desynced_stock_and_is_idempotent(self):
        # شبیه‌سازی حالت قبلی که Product.unit قبلاً عوض شده ولی StockItem با واحد قدیم مانده
        Product.objects.filter(pk=self.product.pk).update(unit=self.unit_gram)
        self.product.refresh_from_db()

        r = self._update_product_unit(self.unit_gram)
        self.assertEqual(r.status_code, 302)
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.unit_id, self.unit_gram.id)
        self.assertEqual(self.stock.quantity, Decimal('2000.0000'))

        # ذخیرهٔ دوباره نباید دوباره ضربدر ۱۰۰۰ کند
        counts = sync_product_unit_on_inventory(self.product)
        self.assertEqual(counts['stock_items'], 0)
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, Decimal('2000.0000'))

    def test_bulk_backfill_syncs_all_previously_changed_products(self):
        # محصول ۱: قبلاً واحدش از کیلوگرم به گرم عوض شده، اما حواله/موجودی/تراکنش قدیمی با کیلوگرم مانده
        r = self._create_voucher('receipt', dest=self.wh, qty='3', price='250000')
        self.assertEqual(r.status_code, 302)
        v_mass = WarehouseVoucher.objects.get(items__product=self.product)
        Product.objects.filter(pk=self.product.pk).update(unit=self.unit_gram)

        # محصول ۲: قبلاً واحدش از عدد به بسته عوض شده (غیرهم‌خانواده)
        cup = Product.objects.create(
            name='قاشق', category=self.cat, unit=self.unit_piece, min_stock=1, cafe=self.cafe
        )
        cup_stock = StockItem.objects.create(
            product=cup, warehouse=self.wh, quantity=Decimal('10.0000'), unit=self.unit_piece
        )
        self._create_voucher('receipt', product=cup, unit=self.unit_piece, dest=self.wh, qty='5', price='1000')
        v_cup = WarehouseVoucher.objects.get(items__product=cup)
        Product.objects.filter(pk=cup.pk).update(unit=self.unit_pack)

        totals = sync_all_desynced_product_units()
        self.assertEqual(totals['products'], 2)
        self.assertEqual(totals['stock_items'], 2)
        self.assertEqual(totals['voucher_items'], 2)
        self.assertEqual(totals['transactions'], 2)

        self.stock.refresh_from_db()
        self.assertEqual(self.stock.unit_id, self.unit_gram.id)
        self.assertEqual(self.stock.quantity, Decimal('5000.0000'))
        vi_mass = v_mass.items.first()
        self.assertEqual(vi_mass.unit_id, self.unit_gram.id)
        self.assertEqual(vi_mass.base_quantity, Decimal('3000.0000'))
        self.assertEqual(vi_mass.unit_price, Decimal('250.00'))

        cup_stock.refresh_from_db()
        self.assertEqual(cup_stock.unit_id, self.unit_pack.id)
        self.assertEqual(cup_stock.quantity, Decimal('15.0000'))
        vi_cup = v_cup.items.first()
        self.assertEqual(vi_cup.unit_id, self.unit_pack.id)
        self.assertEqual(vi_cup.base_quantity, Decimal('5.0000'))

        # اجرای مجدد کاملاً بی‌اثر (idempotent) است
        totals2 = sync_all_desynced_product_units()
        self.assertEqual(totals2['products'], 0)
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.quantity, Decimal('5000.0000'))

        # همچنین فراخوانی تابع مایگریشن ۰۱۰۴ با مدل‌های تاریخی apps بدون خطا کار می‌کند
        from importlib import import_module
        from django.apps import apps
        mig = import_module('purchases.migrations.0104_sync_product_units_on_inventory')
        Product.objects.filter(pk=self.product.pk).update(unit=self.unit_kg)
        mig.sync_existing_product_units(apps, None)
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.unit_id, self.unit_kg.id)
        self.assertEqual(self.stock.quantity, Decimal('5.0000'))
