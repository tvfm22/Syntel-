# Generated manually for assigning default destination_warehouse to existing products

from django.db import migrations


def populate_destination_warehouses(apps, schema_editor):
    from purchases.services.product_warehouse import (
        find_cafe_warehouses_by_key,
        resolve_default_destination_warehouse,
    )

    Product = apps.get_model('purchases', 'Product')
    Warehouse = apps.get_model('purchases', 'Warehouse')
    Cafe = apps.get_model('purchases', 'Cafe')

    wh_map_by_cafe = {
        cafe.id: find_cafe_warehouses_by_key(cafe, warehouse_qs=Warehouse.objects)
        for cafe in Cafe.objects.all()
    }

    to_update = []
    for product in Product.objects.select_related('category', 'category__parent', 'cafe').all():
        if product.destination_warehouse_id is not None or not product.cafe_id:
            continue
        wh_map = wh_map_by_cafe.get(product.cafe_id) or {}
        if not wh_map:
            continue
        wh = resolve_default_destination_warehouse(
            product.name, product.category, product.cafe, warehouse_map=wh_map
        )
        if wh is not None:
            product.destination_warehouse_id = wh.id
            to_update.append(product)

    if to_update:
        Product.objects.bulk_update(to_update, ['destination_warehouse'])


class Migration(migrations.Migration):

    dependencies = [
        ('purchases', '0106_add_product_destination_warehouse'),
    ]

    operations = [
        migrations.RunPython(
            populate_destination_warehouses,
            reverse_code=migrations.RunPython.noop,
        ),
    ]
