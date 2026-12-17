from io import StringIO

from django.core.management import call_command
from django.test import TestCase

from apps.dashboard.models import Product


class NormalizeTitlesTests(TestCase):
    def test_sku_rules(self):
        rows = [
            ('ae', 'FTD-KNG-GRY', 'Fitted Bedsheet - King - Grey', 'Fitted Sheet - King - Grey'),
            ('sa', 'FTD-DKG-KG', 'Turkish Towel - King - Dark Grey', 'Fitted Sheet - King - Dark Grey'),
            ('uk', 'PLC-KG-GRY', 'Pillow case - King - Grey', 'Pillow Case - King - Grey'),
            ('ae', 'DT-4-GRN-TW', 'Dish Cloth - Pack-4 - Green', 'Dish Towel - 4-Pack - Green'),
            ('usa', 'DT-4-GRN-TW', 'Dish Towel - 4-Pack - Grey', 'Dish Towel - 4-Pack - Green'),
            ('uk', 'FTD-DBL-WHT', 'Fitted Sheet - Double - White', 'Fitted Sheet - Double - White'),
            ('ae', 'TWL-WHT-BTH-6', 'Turkish Towel - pack 6 - white', 'Turkish Towel - pack 6 - white'),
            ('ae', 'AMZN.GR.FTD-KNG-GRY-X1-LN', 'Fitted Bedsheet - King - Grey', 'Fitted Sheet - King - Grey'),
        ]
        for i, (mp, sku, t, _) in enumerate(rows):
            Product.objects.create(marketplace=mp, sku=sku, asin=f'A{i}', title=t)
        call_command('normalize_product_titles', stdout=StringIO())          # dry run
        self.assertEqual(Product.objects.get(asin='A0').title, rows[0][2])
        call_command('normalize_product_titles', '--apply', stdout=StringIO())
        for i, row in enumerate(rows):
            self.assertEqual(Product.objects.get(asin=f'A{i}').title, row[3], row[1])
