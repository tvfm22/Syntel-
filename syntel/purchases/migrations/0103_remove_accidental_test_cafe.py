"""Safely remove the accidental 'کافه تست' (code='main') row if it has no linked data."""

from django.db import migrations


def remove_accidental_test_cafe(apps, schema_editor):
    Cafe = apps.get_model('purchases', 'Cafe')
    candidates = list(Cafe.objects.filter(code='main', name='کافه تست'))
    if not candidates:
        return

    for cafe in candidates:
        has_related = False
        for rel in Cafe._meta.related_objects:
            related_model = rel.related_model
            field_name = rel.field.name
            if related_model.objects.filter(**{field_name: cafe.pk}).exists():
                has_related = True
                break
        if not has_related:
            cafe.delete()


class Migration(migrations.Migration):

    dependencies = [
        ('purchases', '0102_assets_module'),
    ]

    operations = [
        migrations.RunPython(remove_accidental_test_cafe, migrations.RunPython.noop),
    ]
