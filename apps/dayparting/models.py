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
from decimal import Decimal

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


class AdsBudgetRule(models.Model):
    """An Amazon budget rule attached to a campaign (schedule- or performance-based)."""
    marketplace  = models.CharField(max_length=8)
    ad_product   = models.CharField(max_length=4)
    campaign_id  = models.CharField(max_length=32)
    rule_id      = models.CharField(max_length=64)
    name         = models.CharField(max_length=256, blank=True)
    rule_type    = models.CharField(max_length=24, blank=True, help_text='SCHEDULE | PERFORMANCE')
    state        = models.CharField(max_length=24, blank=True)
    status       = models.CharField(max_length=24, blank=True, help_text="Amazon's ACTIVE / EXPIRED / PENDING")
    increase_pct = models.DecimalField(max_digits=8, decimal_places=2, null=True)
    details      = models.JSONField(default=dict)
    synced_at    = models.DateTimeField()

    class Meta:
        db_table = 'dp_ads_budget_rule'
        unique_together = [['marketplace', 'campaign_id', 'rule_id']]


def blank_grid(value=1.0):
    return [[value] * 24 for _ in range(7)]


class DaypartSchedule(models.Model):
    """
    A campaign's weekly dayparting schedule (7 days x 24 local hours).

    status:
      recommended — written by the engine, not yet reviewed
      draft       — edited by a person, not active
      active      — Pulse executes it every hour (Phase 3)
      paused      — kept, not executed; the campaign is back on its base
      superseded  — replaced by a newer recommendation or version

    Bids are always base x multiplier: the grid holds multipliers, never bids.
    """
    STATUS = [('recommended', 'Recommended'), ('draft', 'Draft'), ('active', 'Active'),
              ('paused', 'Paused'), ('superseded', 'Superseded')]
    marketplace   = models.CharField(max_length=8)
    ad_product    = models.CharField(max_length=4, choices=AD_PRODUCTS)
    campaign_id   = models.CharField(max_length=32)
    status        = models.CharField(max_length=12, choices=STATUS, default='recommended')
    version       = models.PositiveIntegerField(default=1)

    use_bids      = models.BooleanField(default=True)
    use_budget    = models.BooleanField(default=False)
    use_pause     = models.BooleanField(default=False)
    use_placement = models.BooleanField(default=False)

    bid_grid       = models.JSONField(default=blank_grid, help_text='7x24 multipliers, Mon=0')
    pause_grid     = models.JSONField(default=list, blank=True, help_text='7x24 booleans; True = paused')
    placement_grid = models.JSONField(default=dict, blank=True,
                                      help_text='{"top"|"rest"|"product": 7x24 percentages}')
    topup_plan     = models.JSONField(default=list, blank=True,
                                      help_text='7 entries: {"from_hour": h, "amount": x} or null')

    min_multiplier  = models.DecimalField(max_digits=4, decimal_places=2, default=Decimal('0.50'))
    max_multiplier  = models.DecimalField(max_digits=4, decimal_places=2, default=Decimal('1.50'))
    topup_daily_cap   = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    topup_monthly_cap = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    target_acos     = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True,
                                          help_text='Override, %; blank = break-even ACoS')

    evidence     = models.JSONField(default=dict, blank=True,
                                    help_text='Window, cell stats, break-even, expected impact, warnings')
    conflicts    = models.JSONField(default=list, blank=True, help_text='Blocking / warning findings at last check')
    created_at   = models.DateTimeField(auto_now_add=True)
    updated_at   = models.DateTimeField(auto_now=True)
    created_by   = models.CharField(max_length=128, blank=True, help_text="'engine' or a user's email")
    approved_by  = models.CharField(max_length=128, blank=True)
    activated_at = models.DateTimeField(null=True, blank=True)
    paused_at    = models.DateTimeField(null=True, blank=True)

    # Phase 3 execution state
    pulse_paused_campaign = models.BooleanField(default=False,
                              help_text='True only while the campaign is paused BY PULSE (pause window)')
    pause_suppressed = models.BooleanField(default=False,
                              help_text='Someone re-enabled the campaign during a pause window: no re-pause until it ends')
    restore_pending = models.BooleanField(default=False,
                              help_text='Settings must be put back to base (schedule paused/stopped)')
    fail_streak     = models.PositiveSmallIntegerField(default=0)
    last_run_at     = models.DateTimeField(null=True, blank=True)
    last_run_status = models.CharField(max_length=16, blank=True)
    last_run_note   = models.CharField(max_length=500, blank=True)

    class Meta:
        db_table = 'dp_schedule'
        indexes = [models.Index(fields=['marketplace', 'campaign_id', 'status'], name='dp_sched_mp_camp')]

    def __str__(self):
        return f'{self.marketplace} {self.campaign_id} v{self.version} {self.status}'



class DaypartBase(models.Model):
    """
    The value a setting returns to, captured at Apply. Hourly targets are
    always computed from base_value, never from the previous hour.
    last_set_value is what Pulse last wrote AND Amazon confirmed; a current
    Amazon value equal to neither means someone changed it outside Pulse.
    """
    schedule     = models.ForeignKey(DaypartSchedule, on_delete=models.CASCADE, related_name='bases')
    marketplace  = models.CharField(max_length=8)
    ad_product   = models.CharField(max_length=4)
    campaign_id  = models.CharField(max_length=32)
    entity_type  = models.CharField(max_length=10, help_text='campaign | keyword | target | adgroup')
    entity_id    = models.CharField(max_length=32)
    field        = models.CharField(max_length=24, help_text='bid | budget | state | placement_top | ...')
    base_value   = models.CharField(max_length=64)
    last_set_value = models.CharField(max_length=64, blank=True)
    last_set_at  = models.DateTimeField(null=True, blank=True)
    updated_from = models.CharField(max_length=16, default='activation',
                                    help_text='activation | first_seen | manual_edit')
    updated_at   = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'dp_base'
        unique_together = [['schedule', 'entity_type', 'entity_id', 'field']]


class DaypartRun(models.Model):
    """One hourly execution pass for one marketplace (duplicate-job protection)."""
    marketplace = models.CharField(max_length=8)
    local_date  = models.DateField()
    local_hour  = models.PositiveSmallIntegerField()
    attempt     = models.PositiveSmallIntegerField(default=1)
    status      = models.CharField(max_length=12, default='running',
                                   help_text='running | ok | partial | failed | skipped')
    started_at  = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True)
    counts      = models.JSONField(default=dict)
    note        = models.TextField(blank=True)

    class Meta:
        db_table = 'dp_run'
        unique_together = [['marketplace', 'local_date', 'local_hour']]


class DaypartChange(models.Model):
    """Every change Pulse sent to Amazon, with what Amazon held before and confirmed after."""
    run          = models.ForeignKey(DaypartRun, null=True, on_delete=models.SET_NULL, related_name='changes')
    schedule     = models.ForeignKey(DaypartSchedule, null=True, on_delete=models.SET_NULL, related_name='changes')
    marketplace  = models.CharField(max_length=8)
    ad_product   = models.CharField(max_length=4)
    campaign_id  = models.CharField(max_length=32)
    entity_type  = models.CharField(max_length=10)
    entity_id    = models.CharField(max_length=32)
    field        = models.CharField(max_length=24)
    lever        = models.CharField(max_length=12, help_text='bids | pause | budget | placement | restore')
    before_value = models.CharField(max_length=64, blank=True)
    target_value = models.CharField(max_length=64)
    confirmed_value = models.CharField(max_length=64, blank=True)
    status       = models.CharField(max_length=14, help_text='applied | failed | verify_failed | dry_run')
    reason       = models.CharField(max_length=300, blank=True)
    created_at   = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'dp_change'
        indexes = [models.Index(fields=['marketplace', 'campaign_id', '-created_at'], name='dp_dc_mp_camp'),
                   models.Index(fields=['-created_at'], name='dp_dc_time')]


class DaypartTopup(models.Model):
    """One budget top-up for one ads-account day: allocated once, never stacked."""
    schedule     = models.ForeignKey(DaypartSchedule, on_delete=models.CASCADE, related_name='topups')
    marketplace  = models.CharField(max_length=8)
    campaign_id  = models.CharField(max_length=32)
    ads_date     = models.DateField()
    base_budget  = models.DecimalField(max_digits=12, decimal_places=2)
    allocated    = models.DecimalField(max_digits=12, decimal_places=2)
    applied_at   = models.DateTimeField(null=True)
    restored_at  = models.DateTimeField(null=True)
    day_spend    = models.DecimalField(max_digits=12, decimal_places=2, null=True,
                                       help_text='Campaign spend that ads day (filled next day)')
    extra_spent  = models.DecimalField(max_digits=12, decimal_places=2, null=True,
                                       help_text='max(0, day spend - base budget): top-up actually used')

    class Meta:
        db_table = 'dp_topup'
        unique_together = [['schedule', 'ads_date']]


class DaypartControl(models.Model):
    """Global switches. One row (key='global')."""
    key               = models.CharField(max_length=16, unique=True, default='global')
    execution_enabled = models.BooleanField(default=False, help_text='Kill switch: off = restore everything to base')
    dry_run           = models.BooleanField(default=True, help_text='Compute and log changes without sending them')
    daily_spend_ceiling = models.JSONField(default=dict, blank=True,
                          help_text='{marketplace: amount}; crossing it pauses that marketplace\'s schedules')
    updated_by        = models.CharField(max_length=128, blank=True)
    updated_at        = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'dp_control'

    @classmethod
    def get(cls):
        obj, _ = cls.objects.get_or_create(key='global')
        return obj
