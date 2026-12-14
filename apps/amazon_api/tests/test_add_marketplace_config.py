"""add_marketplace_config: a new marketplace reuses an existing seller / Ads
login, gets its own marketplace id and the right Ads profile, never crosses
Amazon regions, and never prints a credential."""
from __future__ import annotations

from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from apps.amazon_api.models import AmazonAPIConfig

PROFILES = [
    {'profileId': 111, 'countryCode': 'US', 'accountInfo': {'type': 'seller'}},
    {'profileId': 222, 'countryCode': 'CA', 'accountInfo': {'type': 'seller'}},
    {'profileId': 333, 'countryCode': 'FR', 'accountInfo': {'type': 'seller'}},
    {'profileId': 334, 'countryCode': 'FR', 'accountInfo': {'type': 'vendor'}},
    {'profileId': 444, 'countryCode': 'DE', 'accountInfo': {'type': 'seller'}},
]
SECRET = 'rt-SECRET-should-never-print'


def make(mp, ads=False):
    c = AmazonAPIConfig(marketplace=mp, label=mp, lwa_client_id='cid',
                        lwa_client_secret='csec', refresh_token=SECRET,
                        seller_id='S1')
    if ads:
        c.ads_client_id, c.ads_client_secret = 'aid', 'asec'
        c.ads_refresh_token, c.ads_profile_id = SECRET + '-ads', '999'
    c.save()
    return c


class AddMarketplaceConfigTests(TestCase):

    def run_cmd(self, *args):
        out = StringIO()
        resp = mock.Mock(status_code=200)
        resp.json.return_value = PROFILES
        with mock.patch('requests.get', return_value=resp), \
             mock.patch('apps.amazon_api.services.AdsAPIClient._get_ads_token',
                        return_value='tok'), \
             mock.patch('apps.amazon_api.services.SPAPIClient.test_connection',
                        return_value={}):
            call_command('add_marketplace_config', *args, stdout=out)
        return out.getvalue()

    def test_canada_reuses_usa_logins(self):
        make('usa', ads=True)
        out = self.run_cmd('ca', '--from', 'usa', '--ads-from', 'usa')
        ca = AmazonAPIConfig.objects.get(marketplace='ca')
        self.assertEqual(ca.refresh_token, SECRET)
        self.assertEqual(ca.marketplace_id, 'A2EUQ1WTGCTBG2')
        self.assertEqual(ca.ads_profile_id, '222')
        self.assertTrue(ca.is_active)
        self.assertNotIn(SECRET, out)
        self.assertIn('seller API test: OK', out)

    def test_ads_attached_to_existing_de(self):
        make('de')
        make('uk', ads=True)
        self.run_cmd('de', '--ads-from', 'uk')
        de = AmazonAPIConfig.objects.get(marketplace='de')
        self.assertEqual(de.ads_profile_id, '444')
        self.assertTrue(de.has_ads_credentials())
        self.assertEqual(de.refresh_token, SECRET)          # seller login kept

    def test_vendor_profile_ignored(self):
        make('de')
        make('uk', ads=True)
        self.run_cmd('fr', '--from', 'de', '--ads-from', 'uk')
        self.assertEqual(AmazonAPIConfig.objects.get(marketplace='fr')
                         .ads_profile_id, '333')

    def test_cross_region_seller_login_refused(self):
        make('usa')
        with self.assertRaises(CommandError):
            self.run_cmd('fr', '--from', 'usa')
        self.assertFalse(AmazonAPIConfig.objects.filter(marketplace='fr').exists())

    def test_dry_run_saves_nothing(self):
        make('usa', ads=True)
        out = self.run_cmd('ca', '--from', 'usa', '--ads-from', 'usa', '--dry-run')
        self.assertIn('nothing saved', out)
        self.assertFalse(AmazonAPIConfig.objects.filter(marketplace='ca').exists())

    def test_unknown_marketplace_refused(self):
        with self.assertRaises(CommandError):
            self.run_cmd('xx', '--from', 'usa')

    def test_missing_profile_refused(self):
        make('de')
        make('uk', ads=True)
        with self.assertRaises(CommandError):                 # no NL profile
            self.run_cmd('nl', '--from', 'de', '--ads-from', 'uk')
        self.assertFalse(AmazonAPIConfig.objects.filter(marketplace='nl').exists())
