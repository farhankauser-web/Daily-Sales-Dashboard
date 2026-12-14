"""The EU stock pool replaces the DE one: one Pan-European inventory serves
DE, FR, IT, ES, NL… (apps/core/markets.py). Rows planned under region 'de'
move to 'eu'; warehouses FBA-DE/AWD-DE become FBA-EU/AWD-EU. Sales, PPC and
P&L keep marketplace 'de', which is a real marketplace. Reversible."""
from django.db import migrations

REGION_MODELS = ['Warehouse', 'PlanningSku', 'DemandInput',
                 'InTransitShipment', 'CashFlowPlan', 'CashFlowEntry',
                 'FBATransfer', 'POLineReservation']


def _move(apps, src, dst):
    for name in REGION_MODELS:
        Model = apps.get_model('inventory_planning', name)
        if name == 'CashFlowPlan' and Model.objects.filter(region=dst).exists():
            # region is unique on CashFlowPlan: never collide, keep both
            # visible to an admin instead of silently overwriting.
            continue
        qs = Model.objects.filter(region=src)
        if name == 'PlanningSku':
            # unique (sku, region): a SKU already planned under dst stays put
            qs = qs.exclude(sku__in=Model.objects.filter(region=dst)
                            .values('sku'))
        qs.update(region=dst)
    Warehouse = apps.get_model('inventory_planning', 'Warehouse')
    for kind in ('FBA', 'AWD'):
        old = f'{kind}-{src.upper()}'
        new = f'{kind}-{dst.upper()}'
        if not Warehouse.objects.filter(code=new).exists():
            Warehouse.objects.filter(code=old).update(
                code=new, name=f'Amazon {kind} {dst.upper()}')


def forwards(apps, schema_editor):
    _move(apps, 'de', 'eu')


def backwards(apps, schema_editor):
    _move(apps, 'eu', 'de')


class Migration(migrations.Migration):

    dependencies = [
        ('inventory_planning', '0014_packassembly_intransitline_source_units'),
    ]

    operations = [migrations.RunPython(forwards, backwards)]
