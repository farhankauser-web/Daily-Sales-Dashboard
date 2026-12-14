"""
Amazon → Walmart inventory sync. Every external API is mocked. Each test
pins one guarantee: unknown stock is never pushed as zero, one Amazon SKU's
stock is never advertised on two listings, unchanged SKUs are not pushed,
and Walmart not keeping a push (or being reset to 0) raises an alert.
"""
from __future__ import annotations

from unittest import mock

import requests
from django.test import TestCase, override_settings

from apps.walmart_mcf import pipeline
from apps.walmart_mcf.models import SkuMapping


def http_error(code):
    return requests.HTTPError(response=mock.Mock(status_code=code))


class FakeWalmart:
    """Holds per-SKU quantities like Walmart does; records every PUT."""

    def __init__(self, stock=None, keep=True, ship_nodes=None):
        self.stock = dict(stock or {})
        self.keep = keep                     # False: Walmart ignores PUTs
        self.puts = []
        self.ship_nodes = ship_nodes if ship_nodes is not None else []

    def get_inventory(self, sku, ship_node=None):
        self.ship_nodes.append(ship_node)
        return self.stock.get(sku, 0)

    def update_inventory(self, sku, qty, ship_node=None):
        self.ship_nodes.append(ship_node)
        self.puts.append((sku, qty))
        if self.keep:
            self.stock[sku] = qty
        return {}


@override_settings(WALMART_SHIP_NODE='')
class InventorySyncTests(TestCase):

    def setUp(self):
        sleep = mock.patch.object(pipeline.time, 'sleep')
        self.addCleanup(sleep.stop)
        sleep.start()

    def _amazon(self, counts=None, errors=None):
        """counts: amazon_sku → blank-box units; errors: amazon_sku → list of
        exceptions raised (in order) before the count is returned."""
        counts, errors = counts or {}, {k: list(v) for k, v in
                                        (errors or {}).items()}
        client = mock.Mock()

        def feature_sku(feature, sku):
            if errors.get(sku):
                raise errors[sku].pop(0)
            return {'isEligible': True, 'skuCount': str(counts.get(sku, 0))}
        client.get_mcf_feature_sku.side_effect = feature_sku
        client.get_fba_inventory_summaries_all.return_value = []
        return client

    def _run(self, amazon, walmart, **kw):
        with mock.patch.object(pipeline, '_mcf_client', return_value=amazon), \
             mock.patch.object(pipeline, 'WalmartClient', return_value=walmart), \
             mock.patch.object(pipeline, 'notify_admin') as note:
            res = pipeline.sync_inventory(**kw)
        return res, note

    def test_amazon_failure_never_pushes_zero(self):
        SkuMapping.objects.create(walmart_sku='WM-A', amazon_sku='A')
        SkuMapping.objects.create(walmart_sku='WM-B', amazon_sku='B')
        wm = FakeWalmart({'WM-A': 40, 'WM-B': 7})
        amazon = self._amazon({'B': 9}, errors={'A': [http_error(403)]})
        res, note = self._run(amazon, wm)
        self.assertEqual(wm.puts, [('WM-B', 9)])          # WM-A untouched
        self.assertEqual(wm.stock['WM-A'], 40)
        self.assertEqual(res['skipped_amazon_error'], ['WM-A'])
        self.assertIn('could not be read', note.call_args.args[1])

    def test_throttled_amazon_read_is_retried(self):
        SkuMapping.objects.create(walmart_sku='WM-A', amazon_sku='A')
        wm = FakeWalmart()
        amazon = self._amazon({'A': 12},
                              errors={'A': [http_error(429), http_error(429)]})
        res, _ = self._run(amazon, wm)
        self.assertEqual(wm.puts, [('WM-A', 12)])
        self.assertEqual(res['skipped_amazon_error'], [])

    def test_not_eligible_404_is_a_real_zero(self):
        SkuMapping.objects.create(walmart_sku='WM-A', amazon_sku='A')
        wm = FakeWalmart({'WM-A': 5})
        res, _ = self._run(self._amazon(errors={'A': [http_error(404)]}), wm)
        self.assertEqual(wm.puts, [('WM-A', 0)])

    def test_duplicate_listings_only_new_one_gets_stock(self):
        SkuMapping.objects.create(walmart_sku='TW-GRY-KTH-6', amazon_sku='G')
        SkuMapping.objects.create(walmart_sku='TW-GRY-KTH-6-New', amazon_sku='G')
        SkuMapping.objects.create(walmart_sku='BTH-LG-900 New', amazon_sku='L')
        SkuMapping.objects.create(walmart_sku='BTH-LG-900', amazon_sku='L')
        wm = FakeWalmart({'TW-GRY-KTH-6': 100, 'BTH-LG-900': 3})
        amazon = self._amazon({'G': 4761, 'L': 20})
        res, _ = self._run(amazon, wm)
        self.assertEqual(wm.stock['TW-GRY-KTH-6-New'], 4761)
        self.assertEqual(wm.stock['TW-GRY-KTH-6'], 0)
        self.assertEqual(wm.stock['BTH-LG-900 New'], 20)
        self.assertEqual(wm.stock['BTH-LG-900'], 0)
        self.assertEqual(res['total_units'], 4781)
        # Amazon read once per Amazon SKU, not once per listing
        self.assertEqual(amazon.get_mcf_feature_sku.call_count, 2)

    def test_ambiguous_duplicates_reported_only_in_daily_run(self):
        SkuMapping.objects.create(walmart_sku='X-1', amazon_sku='X')
        SkuMapping.objects.create(walmart_sku='X-2', amazon_sku='X')
        wm = FakeWalmart()
        res, note = self._run(self._amazon({'X': 10}), FakeWalmart())
        self.assertEqual(res['ambiguous_duplicates'][0]['chosen'], 'X-2')
        note.assert_not_called()
        res, note = self._run(self._amazon({'X': 10}), wm, report_gaps=True)
        self.assertIn('no single "-New"', note.call_args.args[1])
        self.assertEqual(wm.stock, {'X-2': 10})

    def test_unchanged_quantity_is_not_pushed(self):
        SkuMapping.objects.create(walmart_sku='WM-A', amazon_sku='A')
        wm = FakeWalmart({'WM-A': 12})
        res, note = self._run(self._amazon({'A': 12}), wm)
        self.assertEqual(wm.puts, [])
        self.assertEqual(res['unchanged'], 1)
        note.assert_not_called()

    def test_walmart_not_keeping_push_alerts(self):
        SkuMapping.objects.create(walmart_sku='WM-A', amazon_sku='A')
        wm = FakeWalmart({'WM-A': 0}, keep=False)
        res, note = self._run(self._amazon({'A': 50}), wm)
        self.assertEqual(res['verify_failed'],
                         [{'walmart_sku': 'WM-A', 'pushed': 50, 'walmart_now': 0}])
        self.assertIn('did not keep', note.call_args.args[1])

    def test_walmart_reset_to_zero_is_detected_and_repaired(self):
        for i in range(3):
            SkuMapping.objects.create(walmart_sku=f'WM-{i}', amazon_sku=f'A{i}')
        wm = FakeWalmart({'WM-0': 0, 'WM-1': 0, 'WM-2': 0})
        res, note = self._run(self._amazon({'A0': 5, 'A1': 6, 'A2': 7}), wm)
        self.assertEqual(len(res['walmart_was_zero']), 3)
        self.assertEqual(wm.stock, {'WM-0': 5, 'WM-1': 6, 'WM-2': 7})
        self.assertIn('reset Walmart inventory', note.call_args.args[1])

    def test_single_restock_from_zero_is_not_a_reset_alert(self):
        SkuMapping.objects.create(walmart_sku='WM-A', amazon_sku='A')
        wm = FakeWalmart({'WM-A': 0})
        res, note = self._run(self._amazon({'A': 30}), wm)
        self.assertEqual(wm.stock['WM-A'], 30)
        note.assert_not_called()

    def test_dry_run_pushes_nothing(self):
        SkuMapping.objects.create(walmart_sku='WM-A', amazon_sku='A')
        wm = FakeWalmart({'WM-A': 1})
        res, _ = self._run(self._amazon({'A': 30}), wm, dry_run=True)
        self.assertEqual(wm.puts, [])
        self.assertEqual(res['items'][0]['action'], 'would_push')

    @override_settings(WALMART_SHIP_NODE='10001080707')
    def test_ship_node_sent_on_read_and_write(self):
        SkuMapping.objects.create(walmart_sku='WM-A', amazon_sku='A')
        wm = FakeWalmart()
        self._run(self._amazon({'A': 3}), wm)
        self.assertTrue(wm.ship_nodes)
        self.assertEqual(set(wm.ship_nodes), {'10001080707'})

    def test_blank_box_gap_report(self):
        SkuMapping.objects.create(walmart_sku='WM-A', amazon_sku='A')
        SkuMapping.objects.create(walmart_sku='WM-B', amazon_sku='B')
        amazon = self._amazon({'A': 0, 'B': 13})
        amazon.get_fba_inventory_summaries_all.return_value = [
            {'sellerSku': 'A', 'inventoryDetails': {'fulfillableQuantity': 96}},
            {'sellerSku': 'B', 'inventoryDetails': {'fulfillableQuantity': 13}}]
        res, note = self._run(amazon, FakeWalmart({'WM-A': 0, 'WM-B': 13}),
                              report_gaps=True)
        self.assertEqual(res['blank_box_gaps'], [
            {'amazon_sku': 'A', 'fba_fulfillable': 96, 'blank_box': 0}])
        self.assertIn('cannot ship blank-box', note.call_args.args[1])

    def test_disabled_mapping_ignored(self):
        SkuMapping.objects.create(walmart_sku='WM-A', amazon_sku='A',
                                  enabled=False)
        wm = FakeWalmart({'WM-A': 9})
        res, _ = self._run(self._amazon({'A': 0}), wm)
        self.assertEqual(wm.puts, [])
        self.assertEqual(res['items'], [])
