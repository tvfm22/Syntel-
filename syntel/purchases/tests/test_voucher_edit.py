"""تست‌های جامع قابلیت ویرایش حواله‌های انبار (پیش‌نویس، ثبت‌شده و نهایی‌شده)."""
from decimal import Decimal

import jdatetime
from django.contrib.auth import get_user_model
from django.utils import timezone

from purchases.models import (
    Cafe,
    Department,
    Product,
    StockItem,
    StockTransaction,
    Unit,
    Warehouse,
    WarehouseVoucher,
)
from purchases.services.inventory import reverse_voucher
from .test_voucher_ui import VoucherUIBaseline

User = get_user_model()


class WarehouseVoucherEditTests(VoucherUIBaseline):

    def setUp(self):
        super().setUp()
        self.product2 = Product.objects.create(
            name='Coffee', category=self.product.category, unit=self.unit, cafe=self.cafe
        )
        self.stock2_a = StockItem.objects.create(
            product=self.product2, warehouse=self.wh_a,
            unit=self.unit, quantity=Decimal('20')
        )
        self.dept = Department.objects.create(name='آشپزخانه', cafe=self.cafe)
        self.dept2 = Department.objects.create(name='بار', cafe=self.cafe)

    def _edit_post(self, voucher, **kwargs):
        data = {
            'action': 'save',
            'date': kwargs.get('date', '1405/08/10'),
            'description': kwargs.get('description', voucher.description or ''),
            'edit_reason': kwargs.get('edit_reason', ''),
            'product_id[]': kwargs.get('product_ids', [str(self.product.id)]),
            'stock_item_id[]': kwargs.get('stock_item_ids', ['']),
            'unit_id[]': kwargs.get('unit_ids', [str(self.unit.id)]),
            'base_quantity[]': kwargs.get('qtys', ['5']),
            'unit_price[]': kwargs.get('prices', ['1000']),
            'item_description[]': kwargs.get('item_descs', ['']),
        }
        if 'source' in kwargs:
            data['source_warehouse'] = str(kwargs['source'].id) if kwargs['source'] else ''
        elif voucher.source_warehouse_id:
            data['source_warehouse'] = str(voucher.source_warehouse_id)
        if 'dest' in kwargs:
            data['dest_warehouse'] = str(kwargs['dest'].id) if kwargs['dest'] else ''
        elif voucher.destination_warehouse_id:
            data['dest_warehouse'] = str(voucher.destination_warehouse_id)
        if 'department' in kwargs:
            data['department'] = str(kwargs['department'].id) if kwargs['department'] else ''
        elif voucher.department_id:
            data['department'] = str(voucher.department_id)
        return self.client.post(self._url('voucher_edit', voucher_id=voucher.id), data=data)

    def test_edit_finalized_receipt_increase_and_decrease_quantity(self):
        # ورود ۵ تا: موجودی ۱۰ -> ۱۵
        self._create_post('receipt', dest=self.wh_a, qty='5', date='1405/08/05')
        v = WarehouseVoucher.objects.get(voucher_type='receipt')
        orig_number = v.voucher_number
        self.stock_a.refresh_from_db()
        self.assertEqual(self.stock_a.quantity, Decimal('15'))

        # افزایش به ۸ تا: مابه‌التفاوت +۳ -> موجودی ۱۸
        r = self._edit_post(v, dest=self.wh_a, qtys=['8'], date='1405/08/12',
                            description='ورود اصلاح‌شده', edit_reason='اصلاح شمارش')
        self.assertEqual(r.status_code, 302)
        v.refresh_from_db()
        self.assertEqual(v.voucher_number, orig_number)
        self.assertEqual(v.status, 'finalized')
        self.assertEqual(v.description, 'ورود اصلاح‌شده')
        self.assertEqual(v.items.first().base_quantity, Decimal('8'))
        expected_date = jdatetime.date(1405, 8, 12).togregorian()
        self.assertEqual(timezone.localtime(v.date).date(), expected_date)

        self.stock_a.refresh_from_db()
        self.assertEqual(self.stock_a.quantity, Decimal('18'))

        txs = list(StockTransaction.objects.filter(voucher=v).order_by('id'))
        self.assertEqual(len(txs), 2)
        self.assertEqual(txs[1].reference_type, 'warehouse_voucher_edit')
        self.assertEqual(txs[1].transaction_type, 'in')
        self.assertEqual(txs[1].quantity, Decimal('3'))
        self.assertEqual(txs[1].previous_quantity, Decimal('15'))
        self.assertEqual(txs[1].new_quantity, Decimal('18'))
        self.assertIn('اصلاح شمارش', txs[1].description)

        # کاهش به ۶ تا: مابه‌التفاوت -۲ -> موجودی ۱۶
        r2 = self._edit_post(v, dest=self.wh_a, qtys=['6'])
        self.assertEqual(r2.status_code, 302)
        self.stock_a.refresh_from_db()
        self.assertEqual(self.stock_a.quantity, Decimal('16'))
        last_tx = StockTransaction.objects.filter(voucher=v).order_by('-id').first()
        self.assertEqual(last_tx.reference_type, 'warehouse_voucher_edit')
        self.assertEqual(last_tx.transaction_type, 'out')
        self.assertEqual(last_tx.quantity, Decimal('2'))

    def test_edit_finalized_receipt_insufficient_stock_rolls_back(self):
        # ورود ۱۰ تا (موجودی ۱۰ -> ۲۰)، سپس خروج ۱۶ تا (موجودی ۴)
        self._create_post('receipt', dest=self.wh_a, qty='10')
        v = WarehouseVoucher.objects.get(voucher_type='receipt')
        self._create_post('issue', source=self.wh_a, qty='16')
        self.stock_a.refresh_from_db()
        self.assertEqual(self.stock_a.quantity, Decimal('4'))

        # کاهش ورود از ۱۰ به ۳ نیاز به کاهش ۷ تا دارد اما فقط ۴ تا هست -> خطا و رول‌بک
        r = self._edit_post(v, dest=self.wh_a, qtys=['3'], description='تلاش ناموفق')
        self.assertEqual(r.status_code, 200)
        self.assertIn('کافی نیست', r.content.decode('utf-8'))

        v.refresh_from_db()
        self.assertEqual(v.items.first().base_quantity, Decimal('10'))
        self.assertNotEqual(v.description, 'تلاش ناموفق')
        self.stock_a.refresh_from_db()
        self.assertEqual(self.stock_a.quantity, Decimal('4'))

        # کاهش از ۱۰ به ۸ (نیاز به کاهش ۲ <= ۴) موفق می‌شود!
        r_ok = self._edit_post(v, dest=self.wh_a, qtys=['8'])
        self.assertEqual(r_ok.status_code, 302)
        self.stock_a.refresh_from_db()
        self.assertEqual(self.stock_a.quantity, Decimal('2'))

    def test_edit_finalized_issue_change_product_moves_stock_atomically(self):
        # خروج ۴ شکر: شکر ۱۰ -> ۶، قهوه ۲۰
        self._create_post('issue', source=self.wh_a, qty='4')
        v = WarehouseVoucher.objects.get(voucher_type='issue')
        self.stock_a.refresh_from_db()
        self.assertEqual(self.stock_a.quantity, Decimal('6'))

        # تغییر محصول به ۷ قهوه: شکر +۴ (-> ۱۰)، قهوه -۷ (-> ۱۳)
        r = self._edit_post(
            v, source=self.wh_a,
            product_ids=[str(self.product2.id)],
            stock_item_ids=[''],
            qtys=['7'],
        )
        self.assertEqual(r.status_code, 302)
        self.stock_a.refresh_from_db()
        self.stock2_a.refresh_from_db()
        self.assertEqual(self.stock_a.quantity, Decimal('10'))
        self.assertEqual(self.stock2_a.quantity, Decimal('13'))

    def test_edit_finalized_transfer_updates_both_warehouses(self):
        # انتقال ۳ تا از wh_a (۱۰ -> ۷) به wh_b (۰ -> ۳)
        self._create_post('transfer', source=self.wh_a, dest=self.wh_b, qty='3')
        v = WarehouseVoucher.objects.get(voucher_type='transfer')
        self.stock_a.refresh_from_db()
        self.stock_b.refresh_from_db()
        self.assertEqual(self.stock_a.quantity, Decimal('7'))
        self.assertEqual(self.stock_b.quantity, Decimal('3'))

        # ویرایش به ۵ تا: wh_a -> ۵، wh_b -> ۵
        r = self._edit_post(v, source=self.wh_a, dest=self.wh_b, qtys=['5'])
        self.assertEqual(r.status_code, 302)
        self.stock_a.refresh_from_db()
        self.stock_b.refresh_from_db()
        self.assertEqual(self.stock_a.quantity, Decimal('5'))
        self.assertEqual(self.stock_b.quantity, Decimal('5'))

    def test_edit_finalized_metadata_only_creates_no_stock_transactions(self):
        self._create_post('receipt', dest=self.wh_a, qty='5', date='1405/08/01')
        v = WarehouseVoucher.objects.get(voucher_type='receipt')
        initial_tx_count = StockTransaction.objects.filter(voucher=v).count()
        self.assertEqual(initial_tx_count, 1)

        r = self._edit_post(
            v, dest=self.wh_a, qtys=['5'], prices=['4500'],
            date='1405/08/20', description='فقط اصلاح تاریخ و قیمت'
        )
        self.assertEqual(r.status_code, 302)
        v.refresh_from_db()
        self.assertEqual(v.description, 'فقط اصلاح تاریخ و قیمت')
        self.assertEqual(v.items.first().unit_price, Decimal('4500'))
        self.assertEqual(StockTransaction.objects.filter(voucher=v).count(), 1)
        self.stock_a.refresh_from_db()
        self.assertEqual(self.stock_a.quantity, Decimal('15'))

    def test_edit_finalized_then_reverse_nets_stock_to_zero(self):
        # موجودی اولیه ۱۰ -> ورود ۵ (۱۵) -> ویرایش به ۹ (۱۹) -> برگشت (-۹ -> ۱۰)
        self._create_post('receipt', dest=self.wh_a, qty='5')
        v = WarehouseVoucher.objects.get(voucher_type='receipt')
        self._edit_post(v, dest=self.wh_a, qtys=['9'])
        self.stock_a.refresh_from_db()
        self.assertEqual(self.stock_a.quantity, Decimal('19'))

        reverse_voucher(v, created_by=self.user, description='لغو کل سند')
        self.stock_a.refresh_from_db()
        self.assertEqual(self.stock_a.quantity, Decimal('10'))

    def test_edit_finalized_direct_delivery_keeps_net_zero(self):
        r = self.client.post(self._url('voucher_create', voucher_type='direct_delivery'), {
            'action': 'submit',
            'dest_warehouse': str(self.wh_a.id),
            'department': str(self.dept.id),
            'product_id[]': [str(self.product.id)],
            'stock_item_id[]': [''],
            'unit_id[]': [str(self.unit.id)],
            'base_quantity[]': ['4'],
            'unit_price[]': ['1000'],
            'item_description[]': [''],
        })
        self.assertEqual(r.status_code, 302)
        v = WarehouseVoucher.objects.get(voucher_type='direct_delivery')
        self.stock_a.refresh_from_db()
        self.assertEqual(self.stock_a.quantity, Decimal('10'))

        r2 = self._edit_post(v, dest=self.wh_a, department=self.dept2, qtys=['9'])
        self.assertEqual(r2.status_code, 302)
        v.refresh_from_db()
        self.assertEqual(v.department_id, self.dept2.id)
        self.assertEqual(v.items.first().base_quantity, Decimal('9'))
        self.stock_a.refresh_from_db()
        self.assertEqual(self.stock_a.quantity, Decimal('10'))

    def test_edit_submitted_adjustment_before_approval(self):
        self._create_post('adjustment', source=self.wh_a, qty='+4', stock_item=self.stock_a)
        v = WarehouseVoucher.objects.get(voucher_type='adjustment')
        self.assertEqual(v.status, 'submitted')

        r = self._edit_post(v, source=self.wh_a, qtys=['-2'], description='تعدیل اصلاح‌شده')
        self.assertEqual(r.status_code, 302)
        v.refresh_from_db()
        self.assertEqual(v.status, 'submitted')
        self.assertEqual(v.description, 'تعدیل اصلاح‌شده')
        self.assertEqual(v.items.first().base_quantity, Decimal('-2'))
        self.assertEqual(StockTransaction.objects.filter(voucher=v).count(), 0)
        self.stock_a.refresh_from_db()
        self.assertEqual(self.stock_a.quantity, Decimal('10'))

    def test_edit_finalized_adjustment_applies_net_delta(self):
        self._create_post('adjustment', source=self.wh_a, qty='+4', stock_item=self.stock_a)
        v = WarehouseVoucher.objects.get(voucher_type='adjustment')
        mgr = User.objects.create_user(
            username='adj_mgr', password='testpass123', role='manager', cafe=self.cafe
        )
        self.client.force_login(mgr)
        self.client.post(self._url('voucher_approve', voucher_id=v.id))
        v.refresh_from_db()
        self.assertEqual(v.status, 'finalized')
        self.stock_a.refresh_from_db()
        self.assertEqual(self.stock_a.quantity, Decimal('14'))

        # ویرایش تعدیل از +۴ به -۲ (مابه‌التفاوت -۶ -> موجودی ۸)
        r = self._edit_post(v, source=self.wh_a, qtys=['-2'], edit_reason='اصلاح انبارگردانی')
        self.assertEqual(r.status_code, 302)
        self.stock_a.refresh_from_db()
        self.assertEqual(self.stock_a.quantity, Decimal('8'))
        last_tx = StockTransaction.objects.filter(voucher=v).order_by('-id').first()
        self.assertEqual(last_tx.reference_type, 'warehouse_voucher_edit')
        self.assertEqual(last_tx.transaction_type, 'adjustment')
        self.assertEqual(last_tx.quantity, Decimal('6'))

    def test_cannot_edit_cancelled_reversed_or_reversal_voucher(self):
        # لغوشده
        self._create_post('receipt', dest=self.wh_a, qty='2', action='draft')
        draft = WarehouseVoucher.objects.get(voucher_type='receipt')
        self.client.post(self._url('voucher_cancel', voucher_id=draft.id))
        r_cancel = self.client.get(self._url('voucher_edit', voucher_id=draft.id))
        self.assertEqual(r_cancel.status_code, 302)

        # برگشت‌خورده و حوالهٔ برگشتی
        self._create_post('issue', source=self.wh_a, qty='2')
        issue_v = WarehouseVoucher.objects.get(voucher_type='issue')
        rev_res = reverse_voucher(issue_v, created_by=self.user, description='برگشت تست')
        r_rev_orig = self.client.get(self._url('voucher_edit', voucher_id=issue_v.id))
        self.assertEqual(r_rev_orig.status_code, 302)
        r_rev_mirror = self.client.get(self._url('voucher_edit', voucher_id=rev_res.voucher.id))
        self.assertEqual(r_rev_mirror.status_code, 302)

    def test_permissions_all_voucher_roles_can_edit_and_accounting_cannot(self):
        self._create_post('receipt', dest=self.wh_a, qty='3')
        v = WarehouseVoucher.objects.get(voucher_type='receipt')

        # مسئول انبار (کاربر دیگر) می‌تواند ویرایش کند و دکمه ویرایش را می‌بیند
        wh_user = User.objects.create_user(
            username='wh_editor', password='testpass123', role='warehouse', cafe=self.cafe
        )
        self.client.force_login(wh_user)
        detail_html = self.client.get(self._url('voucher_detail', voucher_id=v.id)).content.decode('utf-8')
        self.assertIn('ویرایش حواله', detail_html)
        list_html = self.client.get(self._url('voucher_list')).content.decode('utf-8')
        self.assertIn(self._url('voucher_edit', voucher_id=v.id), list_html)
        r_edit = self._edit_post(v, dest=self.wh_a, qtys=['6'])
        self.assertEqual(r_edit.status_code, 302)
        self.stock_a.refresh_from_db()
        self.assertEqual(self.stock_a.quantity, Decimal('16'))

        # حسابداری (فقط مشاهده) اجازهٔ ویرایش ندارد و دکمه را نمی‌بیند
        acc_user = User.objects.create_user(
            username='acc_viewer', password='testpass123', role='accounting', cafe=self.cafe
        )
        self.client.force_login(acc_user)
        acc_detail = self.client.get(self._url('voucher_detail', voucher_id=v.id)).content.decode('utf-8')
        self.assertNotIn('ویرایش حواله', acc_detail)
        acc_list = self.client.get(self._url('voucher_list')).content.decode('utf-8')
        self.assertNotIn(self._url('voucher_edit', voucher_id=v.id), acc_list)
        r_forbidden = self.client.get(self._url('voucher_edit', voucher_id=v.id))
        self.assertIn(r_forbidden.status_code, (302, 403))

        # کافهٔ دیگر -> 404
        other_cafe = Cafe.objects.create(name='Other', code='other')
        other_mgr = User.objects.create_user(
            username='other_mgr', password='testpass123', role='manager', cafe=other_cafe
        )
        self.client.force_login(other_mgr)
        r_cross = self.client.get(f'/{other_cafe.code}/vouchers/{v.id}/edit/')
        self.assertEqual(r_cross.status_code, 404)
