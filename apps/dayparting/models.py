"""
Dayparting — Amazon Ads campaign settings as Amazon holds them, their history,
and live budget usage. Phase 1 is read-only: these tables mirror Amazon; nothing
here is written back.

Source labels on every change:
  first_seen — Pulse saw the entity for the first time (no prior value)
  manual     — the value changed outside Pulse (Amazon console, another tool,
               an Amazon budget rule)
  pulse      — Pulse made the change (Phase 3; matched against its change log)
"""
from django.db import models

AD_PRODUCTS = [('sp', 'Sponsored Products'), ('sb', 'Sponsored Brands'), ('sd', 'Sponsored Display')]
SOURCES = [('first_seen', 'First seen'), ('manual', 'Outside Pulse'), ('pulse', 'Pulse')]


class AdsCampaign(models.Model):
    marketplace       = models.CharField(max_length=8)
    ad_product        = models.CharField(max_length=4, choices=AD_PRODUCTS)
    campaign_id       = models.CharField(max_length=32)
    name              = models.CharField(max_length=256, blank=True)
    state             = models.CharField(max_length=16, help_text='enabled | paused | archived | other')
    budget            = models.DecimalField(max_digits=12, decimal_places=2, null=True)
    budget_type       = models.CharField(max_length=16, blank=True)
    bidding_strategy  = models.CharField(max_length=48, blank=True)
    placement_top     = models.IntegerField(null=True, help_text='Top of search adjustment, %')
    placement_rest    = models.IntegerField(null=True, help_text='Rest of search adjustment, %')
    placement_product = models.IntegerField(null=True, help_text='Product pages adjustment, %')
    audience_adjustments = models.JSONField(default=list, blank=True,
                            help_text='Shopper-cohort / audience bid adjustments as Amazon returns them')
    portfolio_id      = models.CharField(max_length=32, blank=True)
    start_date        = models.DateField(null=True)
    end_date          = models.DateField(null=True)
    raw               = models.JSONField(default=dict, blank=True)
    first_seen_at     = models.DateTimeField(auto_now_add=True)
    synced_at         = models.DateTimeField()
    last_change_at    = models.DateTimeField(null=True)
    last_change_source = models.CharField(max_length=12, choices=SOURCES, blank=True)

    class Meta:
        db_table = 'dp_ads_campaign'
        unique_together = [['marketplace', 'campaign_id']]
        indexes = [models.Index(fields=['marketplace', 'ad_product', 'state'], name='dp_camp_mp_state')]

    def __str__(self):
        return f'{self.marketplace} {self.ad_product} {self.name or self.campaign_id}'


class AdsBidEntity(models.Model):
    """A bid Pulse may multiply: a keyword, a target, or an ad group's default bid."""
    ENTITY_TYPES = [('keyword', 'Keyword'), ('target', 'Target'), ('adgroup', 'Ad group default bid')]
    marketplace   = models.CharField(max_length=8)
    ad_product    = models.CharField(max_length=4, choices=AD_PRODUCTS)
    entity_type   = models.CharField(max_length=8, choices=ENTITY_TYPES)
    entity_id     = models.CharField(max_length=32)
    campaign_id   = models.CharField(max_length=32)
    ad_group_id   = models.CharField(max_length=32, blank=True)
    label         = models.CharField(max_length=300, blank=True, help_text='Keyword text or target expression')
    match_type    = models.CharField(max_length=24, blank=True)
    state         = models.CharField(max_length=16)
    bid           = models.DecimalField(max_digits=10, decimal_places=2, null=True,
                                        help_text='Null = no own bid (uses the ad group default)')
    synced_at     = models.DateTimeField()
    last_change_at     = models.DateTimeField(null=True)
    last_change_source = models.CharField(max_length=12, choices=SOURCES, blank=True)

    class Meta:
        db_table = 'dp_ads_bid_entity'
        unique_together = [['marketplace', 'ad_product', 'entity_type', 'entity_id']]
        indexes = [models.Index(fields=['marketplace', 'campaign_id'], name='dp_bid_mp_camp')]


class AdsSettingChange(models.Model):
    """One changed field on one entity, as observed by the hourly sync."""
    marketplace  = models.CharField(max_length=8)
    ad_product   = models.CharField(max_length=4)
    entity_type  = models.CharField(max_length=10, help_text='campaign | keyword | target | adgroup')
    entity_id    = models.CharField(max_length=32)
    campaign_id  = models.CharField(max_length=32)
    field        = models.CharField(max_length=32)
    old_value    = models.CharField(max_length=128, blank=True)
    new_value    = models.CharField(max_length=128, blank=True)
    source       = models.CharField(max_length=12, choices=SOURCES)
    observed_at  = models.DateTimeField()

    class Meta:
        db_table = 'dp_ads_setting_change'
        indexes = [models.Index(fields=['marketplace', 'campaign_id', '-observed_at'], name='dp_chg_mp_camp'),
                   models.Index(fields=['-observed_at'], name='dp_chg_time')]


class AdsBudgetUsage(models.Model):
    """Amazon's budget-usage reading for a campaign at one poll."""
    marketplace      = models.CharField(max_length=8)
    ad_product       = models.CharField(max_length=4)
    campaign_id      = models.CharField(max_length=32)
    observed_at      = models.DateTimeField()
    budget           = models.DecimalField(max_digits=12, decimal_places=2, null=True)
    usage_pct        = models.DecimalField(max_digits=8, decimal_places=2)
    usage_updated_at = models.DateTimeField(null=True, help_text="Amazon's timestamp for the reading")

    class Meta:
        db_table = 'dp_ads_budget_usage'
        indexes = [models.Index(fields=['marketplace', 'campaign_id', '-observed_at'], name='dp_bu_mp_camp'),
                   models.Index(fields=['marketplace', '-observed_at'], name='dp_bu_mp_time')]
