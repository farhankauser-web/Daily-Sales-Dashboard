"""
One way to tell a human that something needs attention.

Every system alert lands on the Pulse Alerts page (ix_alerts), and is
emailed as well when SMTP is configured (EMAIL_HOST + ALERT_EMAILS in .env).
Until 14 Dec 2026 alerts were "emailed" with no mail server and no
recipients configured, so they only ever reached a log file.
"""
from __future__ import annotations

import logging
from datetime import timedelta

from django.conf import settings

logger = logging.getLogger(__name__)

# The same unresolved alert is not raised again within this window, so a
# job running every 2 hours does not flood the Alerts page.
REPEAT_WINDOW = timedelta(hours=6)


def alert_recipients() -> list[str]:
    return (list(getattr(settings, 'ALERT_EMAILS', []) or [])
            or list(getattr(settings, 'WALMART_MCF_ALERT_EMAILS', []) or [])
            or [a[1] for a in getattr(settings, 'ADMINS', [])])


def raise_alert(title: str, body: str, *, severity: str = 'warning',
                category: str = 'system', marketplace: str = '',
                email_prefix: str = '[Pulse]') -> bool:
    """Record (and email, when configured) one alert. Never raises: an alert
    failing must not break the job that raised it. Returns True when a new
    alert row was written, False when deduplicated or on failure."""
    logger.warning('[ALERT] %s — %s', title, body[:500])
    created = False
    try:
        from django.utils import timezone
        from apps.dashboard.models import Alert
        recent = Alert.objects.filter(
            title=title[:128], is_resolved=False,
            created_at__gte=timezone.now() - REPEAT_WINDOW).exists()
        if not recent:
            Alert.objects.create(title=title[:128], message=body,
                                 severity=severity, category=category,
                                 marketplace=marketplace)
            created = True
    except Exception:
        logger.exception('alert row write failed')

    recipients = alert_recipients()
    if created and recipients and getattr(settings, 'EMAIL_HOST', ''):
        try:
            from django.core.mail import send_mail
            send_mail(f'{email_prefix} {title}', body,
                      getattr(settings, 'DEFAULT_FROM_EMAIL',
                              'alerts@infinitee.biz'),
                      recipients, fail_silently=True)
        except Exception:
            logger.exception('alert email failed')
    return created
