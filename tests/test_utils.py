import hashlib
import pytest
from django_scopes import scopes_disabled
from helpers import (
    ALIAS,
    CANCELED,
    CONFIRMED,
    CREATED,
    FAILED,
    MAC_SECRET,
    PENDING,
    REFUNDED,
)
from xpay_simulator import STATUS

from pretix_xpay.utils import (
    encode_order_id,
    generate_mac,
    get_alias_key,
    get_mac_secret_pass,
    get_xpay_api_url,
    is_refund_enabled,
    mark_payment_canceled,
    translate_language,
)

pytestmark = pytest.mark.django_db


# --- mark_payment_canceled ---


@pytest.mark.parametrize("state", [CREATED, PENDING])
def test_open_payments_are_canceled(shop, state):
    payment = shop.new_payment(state)
    with scopes_disabled():
        db = payment.db
        assert mark_payment_canceled(db, info={"foo": "bar"}, log_data={"a": 1})
        assert db.state == CANCELED, "The given object must be updated too"
        assert db.info_data == {"foo": "bar"}
        log = db.order.all_logentries().get(
            action_type="pretix.event.order.payment.canceled"
        )
        assert log.parsed_data["data"] == {"a": 1}


@pytest.mark.parametrize("state", [CONFIRMED, REFUNDED, FAILED, CANCELED])
def test_finished_payments_are_left_untouched(shop, state):
    payment = shop.new_payment(state)
    with scopes_disabled():
        assert not mark_payment_canceled(payment.db, info={"foo": "bar"})
        assert payment.db.info_data == {}
        assert not payment.order.all_logentries().exists()
    assert payment.state == state


def test_payment_confirmed_in_the_meanwhile(shop):
    payment = shop.new_payment()
    old = payment.db
    payment.set(state=CONFIRMED)
    with scopes_disabled():
        assert not mark_payment_canceled(old)
    assert payment.state == CONFIRMED


# --- Transaction code ---


def test_transaction_codes_are_different(shop):
    first = shop.new_payment()
    second = first.pay_again()
    third = shop.new_payment()
    codes = {first.transaction, second.transaction, third.transaction}
    assert len(codes) == 3
    assert all(2 <= len(code) <= 30 for code in codes), "Limits of XPay"


def test_transaction_code_is_stable_and_depends_on_the_salt(shop):
    payment = shop.new_payment()

    def code():
        with scopes_disabled():
            db = payment.db
            return encode_order_id(db, db.order.event, db.payment_provider)

    assert code() == code() == payment.transaction
    shop.setting(order_id_salt="another salt")
    assert code() != payment.transaction


# --- MAC ---


@pytest.mark.parametrize("algorithm", ["sha1", "sha256"])
def test_mac(shop, algorithm):
    shop.setting(hash=algorithm)
    provider = shop.new_payment().db.payment_provider
    expected = hashlib.new(algorithm, f"a=1b=2{MAC_SECRET}".encode()).hexdigest()
    assert generate_mac([("a", 1), ("b", "2")], provider) == expected


# --- Test mode ---


@pytest.mark.parametrize("with_test_keys", [True, False])
@pytest.mark.parametrize("testmode", [True, False])
def test_test_mode(shop, testmode, with_test_keys):
    if with_test_keys:
        shop.setting(test_alias_key="TEST_ALIAS", test_mac_secret_pass="test")
    shop.event.testmode = testmode
    shop.event.save()
    provider = shop.new_payment().db.payment_provider
    use_test = testmode and with_test_keys
    assert get_alias_key(provider) == ("TEST_ALIAS" if use_test else ALIAS)
    assert get_mac_secret_pass(provider) == ("test" if use_test else MAC_SECRET)
    assert ("int-ecommerce" in get_xpay_api_url(provider)) == testmode


@pytest.mark.parametrize("testmode", [True, False])
def test_the_poller_uses_the_right_server(shop, xpay, testmode):
    shop.event.testmode = testmode
    shop.event.save()
    shop.new_payment()
    shop.poll()
    host = "int-ecommerce.nexi.it" if testmode else "ecommerce.nexi.it"
    assert xpay.urls == [f"https://{host}/ecomm/api/bo/{STATUS}"]


# --- Others ---


@pytest.mark.parametrize(
    "value,enabled",
    [
        (True, True),
        ("True", True),
        ("true", True),
        ("1", True),
        ("yes", True),
        (False, False),
        ("False", False),
        ("0", False),
        ("", False),
        (None, False),
        (1, False),
    ],
)
def test_is_refund_enabled(value, enabled):
    class Settings:
        enable_refunds = value

    assert is_refund_enabled(Settings) == enabled


@pytest.mark.parametrize(
    "locale,expected", [("it", "ITA"), ("en", "ENG"), ("de", "GER"), ("nl", "ENG")]
)
def test_translate_language(locale, expected):
    class Order:
        pass

    Order.locale = locale
    assert translate_language(Order) == expected
