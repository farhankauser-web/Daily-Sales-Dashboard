import fcntl
import os
import tempfile
from contextlib import contextmanager


@contextmanager
def single_instance(name: str):
    """Yield True if this process holds the lock, False if another run does."""
    fh = open(os.path.join(tempfile.gettempdir(), f'ix_{name}.lock'), 'w')
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        yield False
        return
    try:
        yield True
    finally:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()


def ads_configs(marketplace=None):
    from apps.amazon_api.models import AmazonAPIConfig
    qs = AmazonAPIConfig.objects.filter(is_active=True).exclude(ads_profile_id='')
    if marketplace:
        qs = qs.filter(marketplace=marketplace)
    return [c for c in qs if c.has_ads_credentials()]
