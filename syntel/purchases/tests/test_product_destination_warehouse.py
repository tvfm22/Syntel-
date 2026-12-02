from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from purchases.models import Cafe, Category, Product, StockItem, Unit, Warehouse, WarehouseVoucher
from purchases.services.product_warehouse import resolve_default_destination_warehouse

User = get_user_model()


class ProductDestinationWarehouseTests(TestCase):
    def setUp(self):
        self.cafe = Cafe.objects.create(name='کافه تست', code='testwh', is_active=True)
        self.wh_central = Warehouse.objects.create(
            cafe=self.cafe, name='انبار مرکزی', code='11001', is_active=True
        )
        self.wh_pos = Warehouse.objects.create(
            cafe=self.cafe, name='سردخانه مثبت صفر', code='11002', is_active=True
        )
        self.wh_neg = Warehouse.objects.create(
            cafe=self.cafe, name='سردخانه منفی صفر', code='11003', is_active=True
        )

        self.cat_meat = Category.objects.create(
            cafe=self.cafe, name='گوشت، مرغ، آبزیان و فرآورده‌های پروتئینی'
        )
        self.cat_dairy = Category.objects.create(
            cafe=self.cafe, name='لبنیات و تخم‌مرغ'
        )
        self.cat_produce = Category.objects.create(
            cafe=self.cafe, name='میوه، صیفی‌جات، سبزیجات و قارچ'
        )
        self.cat_nuts = Category.objects.create(
            cafe=self.cafe, name='خشکبار، مغزیجات، میوه خشک و دانه‌ها'
        )
        self.cat_drinks = Category.objects.create(
            cafe=self.cafe, name='نوشیدنی، قهوه، چای و سیروپ'
        )
        self.unit_kg = Unit.objects.create(cafe=self.cafe, name='کیلوگرم', symbol='kg')

        self.manager = User.objects.create_user(
            username='wh_mgr', password='Password123!', role='manager', cafe=self.cafe
        )

    def test_resolve_default_destination_warehouse_rules(self):
        # سایر دسته‌ها -> انبار مرکزی (حتی «میوه خشک»)
        self.assertEqual(
            resolve_default_destination_warehouse('قهوه اسپرسو', self.cat_drinks, self.cafe),
            self.wh_central,
        )
        self.assertEqual(
            resolve_default_destination_warehouse('توت خشک', self.cat_nuts, self.cafe),
            self.wh_central,
        )

        # میوه و صیفی‌جات -> سردخانه مثبت به جز موارد منجمد/ردکارنت/زرشک
        self.assertEqual(
            resolve_default_destination_warehouse('سیب زمینی', self.cat_produce, self.cafe),
            self.wh_pos,
        )
        for neg_item in ('توت فرنگی مجمد', 'توت فرنگی منجمد', 'انبه اسلایس منجمد', 'آلبالو منجمد', 'ردکارنت', 'زرشک تازه'):
            self.assertEqual(
                resolve_default_destination_warehouse(neg_item, self.cat_produce, self.cafe),
                self.wh_neg,
                msg=f'Expected negative cold storage for {neg_item}',
            )

        # گوشت و مرغ -> سردخانه منفی به جز سوسیس شکاری و هات داگ پرسنلی
        self.assertEqual(
            resolve_default_destination_warehouse('فیله گوساله', self.cat_meat, self.cafe),
            self.wh_neg,
        )
        for pos_meat in ('سوسیس شکاری دست ساز', 'سویسیس شکاری', 'هات داگ روسی (سوسیس پرسنلی)', 'هات داگ پرسنلی'):
            self.assertEqual(
                resolve_default_destination_warehouse(pos_meat, self.cat_meat, self.cafe),
                self.wh_pos,
                msg=f'Expected positive cold storage for {pos_meat}',
            )

        # لبنیات و تخم‌مرغ -> سردخانه مثبت با استثناهای منفی و مرکزی
        self.assertEqual(
            resolve_default_destination_warehouse('تخم مرغ', self.cat_dairy, self.cafe),
            self.wh_pos,
        )
        self.assertEqual(
            resolve_default_destination_warehouse('شیر پرچرب', self.cat_dairy, self.cafe),
            self.wh_pos,
        )
        for neg_dairy in ('کره حیوانی', 'پنیر پیتزا تهران ناپول', 'پنیر پارمسان پودری', 'پنیر پارمسان قالبی', 'پنیر چدار ورقه ای'):
            self.assertEqual(
                resolve_default_destination_warehouse(neg_dairy, self.cat_dairy, self.cafe),
                self.wh_neg,
                msg=f'Expected negative cold storage for {neg_dairy}',
            )
        for central_dairy in ('شیر عسل', 'شیر بادام', 'دوغ 300 سی سی ساده', 'خامه صبحانه', 'خامه حیوانی'):
            self.assertEqual(
                resolve_default_destination_warehouse(central_dairy, self.cat_dairy, self.cafe),
                self.wh_central,
                msg=f'Expected central warehouse for {central_dairy}',
            )

    def test_product_create_auto_and_manual_warehouse(self):
        self.client.force_login(self.manager)
        url = reverse('product_create', kwargs={'cafe_code': self.cafe.code})

        # ایجاد بدون انتخاب دستی انبار -> خودکار سردخانه منفی برای گوشت
        resp = self.client.post(url, {
            'name': 'راسته بره',
            'category': self.cat_meat.id,
            'unit': self.unit_kg.id,
            'min_stock': '0',
            'usage_general': 'general',
            'departments_present': '1',
            'is_active': 'on',
        })
        self.assertEqual(resp.status_code, 302)
        p1 = Product.objects.get(name='راسته بره', cafe=self.cafe)
        self.assertEqual(p1.destination_warehouse, self.wh_neg)

        # ایجاد با انتخاب دستی انبار
        resp2 = self.client.post(url, {
            'name': 'قلم گوساله تازه',
            'category': self.cat_meat.id,
            'unit': self.unit_kg.id,
            'destination_warehouse': self.wh_pos.id,
            'min_stock': '0',
            'usage_general': 'general',
            'departments_present': '1',
            'is_active': 'on',
        })
        self.assertEqual(resp2.status_code, 302)
        p2 = Product.objects.get(name='قلم گوساله تازه', cafe=self.cafe)
        self.assertEqual(p2.destination_warehouse, self.wh_pos)

    def test_product_update_and_list_display(self):
        self.client.force_login(self.manager)
        prod = Product.objects.create(
            name='پنیر فتا',
            category=self.cat_dairy,
            unit=self.unit_kg,
            destination_warehouse=self.wh_pos,
            cafe=self.cafe,
        )
        edit_url = reverse('product_update', kwargs={'cafe_code': self.cafe.code, 'product_id': prod.id})
        resp = self.client.post(edit_url, {
            'name': 'پنیر فتا',
            'category': self.cat_dairy.id,
            'unit': self.unit_kg.id,
            'destination_warehouse': self.wh_central.id,
            'min_stock': '0',
            'usage_general': 'general',
            'departments_present': '1',
            'is_active_present': '1',
            'is_active': 'on',
        })
        self.assertEqual(resp.status_code, 302)
        prod.refresh_from_db()
        self.assertEqual(prod.destination_warehouse, self.wh_central)

        list_url = reverse('product_list', kwargs={'cafe_code': self.cafe.code})
        list_resp = self.client.get(list_url)
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, self.wh_central.name)

    def test_voucher_create_without_selecting_warehouse(self):
        self.client.force_login(self.manager)
        p_meat = Product.objects.create(
            name='گوشت بره',
            category=self.cat_meat,
            unit=self.unit_kg,
            destination_warehouse=self.wh_neg,
            cafe=self.cafe,
        )
        p_dairy = Product.objects.create(
            name='ماست سون',
            category=self.cat_dairy,
            unit=self.unit_kg,
            destination_warehouse=self.wh_pos,
            cafe=self.cafe,
        )
        p_no_wh = Product.objects.create(
            name='کالای بدون انبار',
            category=self.cat_drinks,
            unit=self.unit_kg,
            destination_warehouse=None,
            cafe=self.cafe,
        )

        # ۱) حواله ورود تک‌کالا بدون انتخاب انبار -> خودکار به سردخانه منفی می‌رود
        receipt_url = reverse('voucher_create', kwargs={'cafe_code': self.cafe.code, 'voucher_type': 'receipt'})
        resp = self.client.post(receipt_url, {
            'action': 'submit',
            'date': '1405/08/05',
            'product_id[]': [str(p_meat.id)],
            'stock_item_id[]': [''],
            'unit_id[]': [str(self.unit_kg.id)],
            'base_quantity[]': ['10'],
            'unit_price[]': ['1000'],
            'item_description[]': [''],
        })
        self.assertEqual(resp.status_code, 302)
        v1 = WarehouseVoucher.objects.get(cafe=self.cafe, voucher_type='receipt')
        self.assertEqual(v1.destination_warehouse, self.wh_neg)
        self.assertEqual(v1.status, 'finalized')
        self.assertEqual(StockItem.objects.get(product=p_meat, warehouse=self.wh_neg).quantity, 10)

        # ۲) حواله ورود چندکالا با انبارهای متفاوت بدون انتخاب انبار -> تفکیک خودکار به دو حواله
        resp2 = self.client.post(receipt_url, {
            'action': 'submit',
            'date': '1405/08/05',
            'product_id[]': [str(p_meat.id), str(p_dairy.id)],
            'stock_item_id[]': ['', ''],
            'unit_id[]': [str(self.unit_kg.id), str(self.unit_kg.id)],
            'base_quantity[]': ['5', '4'],
            'unit_price[]': ['1000', '500'],
            'item_description[]': ['', ''],
        })
        self.assertEqual(resp2.status_code, 302)
        self.assertEqual(StockItem.objects.get(product=p_meat, warehouse=self.wh_neg).quantity, 15)
        self.assertEqual(StockItem.objects.get(product=p_dairy, warehouse=self.wh_pos).quantity, 4)

        # ۳) حواله خروج بدون انتخاب انبار -> خودکار از سردخانه منفی کم می‌شود
        issue_url = reverse('voucher_create', kwargs={'cafe_code': self.cafe.code, 'voucher_type': 'issue'})
        resp3 = self.client.post(issue_url, {
            'action': 'submit',
            'date': '1405/08/05',
            'product_id[]': [str(p_meat.id)],
            'stock_item_id[]': [''],
            'unit_id[]': [str(self.unit_kg.id)],
            'base_quantity[]': ['3'],
            'unit_price[]': ['0'],
            'item_description[]': [''],
        })
        self.assertEqual(resp3.status_code, 302)
        self.assertEqual(StockItem.objects.get(product=p_meat, warehouse=self.wh_neg).quantity, 12)

        # ۴) کالای بدون انبار پیش‌فرض و بدون انتخاب انبار -> خطای اعتبارسنجی برمی‌گرداند
        resp4 = self.client.post(receipt_url, {
            'action': 'submit',
            'date': '1405/08/05',
            'product_id[]': [str(p_no_wh.id)],
            'stock_item_id[]': [''],
            'unit_id[]': [str(self.unit_kg.id)],
            'base_quantity[]': ['2'],
            'unit_price[]': ['0'],
            'item_description[]': [''],
        })
        self.assertEqual(resp4.status_code, 200)
        self.assertContains(resp4, 'انبار مقصد را انتخاب کنید')
