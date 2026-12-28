import pytest
from django.core import mail as django_mail
from django.utils import translation
from helpers import Mails, Shop


@pytest.fixture(autouse=True)
def reset_pretix_state():
    from hierarkey.proxy import dirty_cache_keys

    dirty_cache_keys.set(set())
    translation.activate("en")


@pytest.fixture
def shop(db, monkeypatch):
    shop = Shop()
    monkeypatch.setattr("pretix_xpay.xpay_api.requests.post", shop.xpay.post)
    django_mail.outbox = []
    yield shop
    assert shop.xpay.invalid_requests == [], "The plugin sent a wrongly signed request"


@pytest.fixture
def xpay(shop):
    return shop.xpay


@pytest.fixture
def mails(shop):
    return Mails()
