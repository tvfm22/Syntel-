"""همگام‌سازی واحد سوابق قبلی انبار، حواله‌ها و تراکنش‌ها برای محصولاتی که واحدشان قبلاً تغییر کرده است."""

from django.db import migrations


def sync_existing_product_units(apps, schema_editor):
    from purchases.services.inventory import sync_all_desynced_product_units

    models_map = {
        'Product': apps.get_model('purchases', 'Product'),
        'StockItem': apps.get_model('purchases', 'StockItem'),
        'WarehouseVoucherItem': apps.get_model('purchases', 'WarehouseVoucherItem'),
        'StockTransaction': apps.get_model('purchases', 'StockTransaction'),
        'StockRequestItem': apps.get_model('purchases', 'StockRequestItem'),
    }
    sync_all_desynced_product_units(models_map=models_map)


class Migration(migrations.Migration):

    dependencies = [
        ('purchases', '0103_remove_accidental_test_cafe'),
    ]

    operations = [
        migrations.RunPython(sync_existing_product_units, migrations.RunPython.noop),
    ]
