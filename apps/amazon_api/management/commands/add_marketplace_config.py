"""
Connect another Amazon marketplace that an existing seller / Ads login
already covers, without anyone retyping credentials.

One Seller Central account sells in several marketplaces of a region (the
North America account sells in Canada; the EU account in DE, FR, IT, ES, NL)
and one Amazon Ads login holds a profile per country. Pulse keeps one
AmazonAPIConfig per marketplace, so each extra marketplace needs a config
that REUSES those logins with its own marketplace id and Ads profile id.

    manage.py add_marketplace_config ca --from usa --ads-from usa
    manage.py add_marketplace_config fr --from de  --ads-from uk
    manage.py add_marketplace_config de --ads-from uk          # Ads onto DE
    manage.py add_marketplace_config fr --from de --dry-run

The credentials are copied database-to-database and are never printed. The
Ads profile is found by country on the Ads login's own profile list.
"""
from __future__ import annotations

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

SP_FIELDS = ('lwa_client_id', 'lwa_client_secret', 'refresh_token',
             'aws_access_key', 'aws_secret_key', 'aws_role_arn', 'seller_id')
ADS_FIELDS = ('ads_client_id', 'ads_client_secret', 'ads_refresh_token')

# Pulse code → Amazon Ads profile countryCode
ADS_COUNTRY = {'usa': 'US', 'ca': 'CA', 'uk': 'UK', 'de': 'DE', 'fr': 'FR',
               'it': 'IT', 'es': 'ES', 'nl': 'NL', 'ae': 'AE', 'sa': 'SA'}

NAMES = {'usa': 'USA', 'ca': 'Canada', 'uk': 'UK', 'de': 'Germany',
         'fr': 'France', 'it': 'Italy', 'es': 'Spain', 'nl': 'Netherlands',
         'ae': 'UAE', 'sa': 'KSA'}


def find_ads_profile(ads_cfg, target: str) -> str:
    """The seller profile id for `target`'s country on ads_cfg's login."""
    import requests
    from apps.amazon_api.services import AdsAPIClient, _ADS_ENDPOINT_BY_MP
    endpoint = _ADS_ENDPOINT_BY_MP.get(target)
    if not endpoint:
        raise CommandError(f'No Ads endpoint known for "{target}".')
    token = AdsAPIClient(ads_cfg)._get_ads_token()
    r = requests.get(f'{endpoint}/v2/profiles', timeout=20, headers={
        'Authorization': f'Bearer {token}',
        'Amazon-Advertising-API-ClientId': ads_cfg.ads_client_id})
    if r.status_code != 200:
        raise CommandError(f'Ads profile list failed: HTTP {r.status_code}')
    want = ADS_COUNTRY[target]
    hits = [p for p in (r.json() or [])
            if p.get('countryCode') == want
            and (p.get('accountInfo') or {}).get('type') == 'seller']
    if len(hits) != 1:
        raise CommandError(f'Expected one seller Ads profile for {want}, '
                           f'found {len(hits)}.')
    return str(hits[0]['profileId'])


class Command(BaseCommand):
    help = ('Create or complete a marketplace config by reusing the seller '
            '(--from) and/or Ads (--ads-from) login of an existing config.')

    def add_arguments(self, parser):
        parser.add_argument('marketplace')
        parser.add_argument('--from', dest='src', default=None,
                            help='Existing config whose seller login to reuse.')
        parser.add_argument('--ads-from', dest='ads_src', default=None,
                            help='Existing config whose Ads login to reuse.')
        parser.add_argument('--dry-run', action='store_true')

    def handle(self, marketplace, src, ads_src, dry_run, **_):
        from apps.amazon_api.models import AmazonAPIConfig
        mps = settings.AMAZON_MARKETPLACES
        target = marketplace.lower()
        if target not in mps or target not in ADS_COUNTRY:
            raise CommandError(f'Unknown marketplace "{target}". Add it to '
                               f'settings.AMAZON_MARKETPLACES first.')
        cfg = AmazonAPIConfig.objects.filter(marketplace=target).first()
        if cfg is None and not src:
            raise CommandError(f'No "{target}" config yet: pass --from <code> '
                               f'to reuse a seller login.')

        def _load(code, what):
            c = AmazonAPIConfig.objects.filter(marketplace=code).first()
            if not c:
                raise CommandError(f'No "{code}" config to take the {what} from.')
            if mps.get(code, {}).get('endpoint') != mps[target]['endpoint'] \
                    and what == 'seller login':
                raise CommandError(
                    f'"{code}" and "{target}" are in different Amazon regions; '
                    f'a {code.upper()} seller login cannot read {target.upper()}.')
            return c

        changes = []
        if cfg is None:
            source = _load(src, 'seller login')
            if not source.has_sp_api_credentials():
                raise CommandError(f'"{src}" has no seller-API credentials.')
            cfg = AmazonAPIConfig(marketplace=target, is_active=True,
                                  label=f'{NAMES[target]} (via {src.upper()} account)')
            for f in SP_FIELDS:
                setattr(cfg, f, getattr(source, f))
            changes.append(f'seller login copied from {src.upper()}')
        elif src:
            changes.append(f'"{target}" already exists; --from ignored')
        cfg.marketplace_id = mps[target]['id']

        if ads_src:
            ads_cfg = _load(ads_src, 'Ads login')
            if not ads_cfg.has_ads_credentials():
                raise CommandError(f'"{ads_src}" has no Ads credentials.')
            profile = find_ads_profile(ads_cfg, target)
            for f in ADS_FIELDS:
                setattr(cfg, f, getattr(ads_cfg, f))
            cfg.ads_profile_id = profile
            changes.append(f'Ads login from {ads_src.upper()}, '
                           f'{ADS_COUNTRY[target]} profile …{profile[-4:]}')

        for c in changes:
            self.stdout.write(f'  {c}')
        if dry_run:
            self.stdout.write('dry run: nothing saved')
            return
        cfg.save()
        self.stdout.write(self.style.SUCCESS(
            f'{target}: saved (seller API: {cfg.has_sp_api_credentials()}, '
            f'Ads: {cfg.has_ads_credentials() and bool(cfg.ads_profile_id)})'))
        try:
            from apps.amazon_api.services import SPAPIClient
            SPAPIClient(cfg).test_connection()
            self.stdout.write('  seller API test: OK')
        except Exception as exc:
            self.stdout.write(self.style.WARNING(
                f'  seller API test failed: {type(exc).__name__}'))
