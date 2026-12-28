"""The other pages and texts shown by the payment provider"""

import json
import pytest
from django_scopes import scopes_disabled
from helpers import CANCELED, CREATED, FAILED, PENDING, shows

pytestmark = pytest.mark.django_db


def test_settings_page(shop):
    response = shop.admin_client().get(
        "/control/event/furizon/con/settings/payment/xpay"
    )
    assert response.status_code == 200
    page = response.content.decode()
    for field in ("alias_key", "mac_secret_pass", "poll_pending_timeout"):
        assert f"payment_xpay_{field}" in page
    assert "a-very-secret-key" not in page, "The secret must not be shown"


@pytest.mark.parametrize("state", [CREATED, PENDING, CANCELED, FAILED])
def test_customer_sees_the_order_page(shop, state):
    payment = shop.new_payment(state)
    # Otherwise pretix sends him directly to the payment
    with scopes_disabled():
        type(payment.db).objects.filter(pk=payment.pk).update(process_initiated=True)
    response = payment.open(payment.order_url("order"))
    assert response.status_code == 200
    waiting = "We're waiting for an answer from the payment provider"
    assert shows(response.content.decode(), waiting) == (state == PENDING)


def test_personal_data_is_shredded(shop):
    payment = shop.new_payment().authorize()
    shop.poll()
    with scopes_disabled():
        db = payment.db
        db.payment_provider.shred_payment_info(db)
    info = payment.db.info_data
    assert info["_shredded"]
    assert info["codTrans"] == payment.transaction, "Needed to find the payment"
    for personal in ("Mario", "Rossi", "customer@example.org", "453997", "203012"):
        assert personal not in json.dumps(info)


def test_shredding_a_payment_without_info(shop):
    payment = shop.new_payment()
    with scopes_disabled():
        db = payment.db
        db.info = None
        db.payment_provider.shred_payment_info(db)
