"""
Requests which really overlap, while XPay takes its time to answer.

SQLite can't lock a single payment, so these tests need PostgreSQL and are skipped otherwise. To run them:
    PRETIX_DATABASE_BACKEND=postgresql PRETIX_DATABASE_NAME=... PRETIX_DATABASE_USER=... \
    PRETIX_DATABASE_PASSWORD=... PRETIX_DATABASE_HOST=... py.test tests/test_races.py
"""

import pytest
import threading
import time
from django.conf import settings
from django.db import OperationalError, connection, transaction
from django.test import Client
from django_scopes import scopes_disabled
from helpers import CONFIRMED, CREATED, FAILED, Payment
from pretix.base.models import Order
from pretix.base.payment import PaymentException
from xpay_simulator import CAPTURE

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(
        "postgresql" not in settings.DATABASES["default"]["ENGINE"],
        reason="It needs PostgreSQL",
    ),
]

LATENCY = 0.3


class Race:
    def __init__(self, shop):
        self.shop = shop
        self.payment = shop.new_payment().authorize()
        self.ok_url = self.payment.ok_url
        self.ko_url = self.payment.ko_url
        self.unexpected = []

    def browser(self) -> Payment:
        """The same payment, seen from another browser"""
        payment = Payment(self.shop, self.payment.pk)
        payment.client = Client()
        return payment

    def ok(self):
        self.browser().open(self.ok_url)

    def ko(self):
        self.browser().open(self.ko_url)

    def change_method(self):
        self.browser().pay_again()

    def admin_cancel(self):
        payment = self.browser()
        if payment.state != CREATED:
            return
        try:
            payment.cancel()
        except PaymentException:
            pass  # Already confirmed: it's shown to the admin

    def poll(self):
        self.shop.poll()

    def midnight(self):
        self.shop.xpay.midnight_capture()

    def run(self, *actions, delay):
        def run_action(action):
            try:
                action()
            except Exception as e:
                self.unexpected.append(e)
            finally:
                connection.close()

        self.shop.xpay.latency = LATENCY
        threads = [threading.Thread(target=run_action, args=(a,)) for a in actions]
        for thread in threads:
            thread.start()
            time.sleep(delay)
        for thread in threads:
            thread.join(timeout=30)
            assert not thread.is_alive(), "A request is stuck"
        self.shop.xpay.latency = 0

    def check(self):
        payment = self.payment
        if payment.is_paid:
            assert payment.money_held, "PAID WITHOUT MONEY"
        if payment.state == CONFIRMED:
            assert payment.is_paid

        for _ in range(2):
            self.shop.poll()
        assert payment.state in (CONFIRMED, FAILED)
        assert payment.is_paid == payment.money_held
        assert (payment.state == CONFIRMED) == payment.money_held


ACTIONS = ["ok", "ko", "change_method", "admin_cancel", "poll"]


@pytest.mark.parametrize("delay", [0, 0.1, 0.2, 0.35])
@pytest.mark.parametrize(
    "first,second",
    [(a, b) for a in ACTIONS for b in ACTIONS if (a, b) != ("ko", "ko")],
)
def test_two_overlapping_requests(shop, first, second, delay):
    race = Race(shop)
    race.run(getattr(race, first), getattr(race, second), delay=delay)
    assert race.unexpected == []
    race.check()


@pytest.mark.parametrize("delay", [0, 0.1, 0.2])
@pytest.mark.parametrize("action", ACTIONS)
def test_midnight_capture_during_a_request(shop, action, delay):
    race = Race(shop)
    race.run(getattr(race, action), race.midnight, delay=delay)
    assert race.unexpected == []
    race.check()


@pytest.mark.parametrize("last", ["ok", "poll"])
@pytest.mark.parametrize("refund", ["change_method", "admin_cancel"])
def test_three_overlapping_requests(shop, refund, last):
    race = Race(shop)
    race.run(race.ko, getattr(race, refund), getattr(race, last), delay=0.05)
    assert race.unexpected == []
    race.check()


def test_money_is_captured_once(shop, xpay):
    race = Race(shop)
    xpay.calls.clear()
    race.run(race.ok, race.poll, race.ok, race.poll, delay=0.03)
    assert race.payment.is_paid
    assert xpay.calls_to(CAPTURE) == 1


@pytest.mark.parametrize("delay", [0, 0.1, 0.2])
def test_pretix_locks_the_order_first(shop, delay):
    """
    Eg. when an admin marks an order as paid. We lock the payment and then the order, so it can end up in a deadlock:
    PostgreSQL stops one of the two requests, but the money must be right anyway
    """
    race = Race(shop)

    def lock_order_and_cancel():
        with scopes_disabled(), transaction.atomic():
            Order.objects.select_for_update().get(pk=race.payment.order_pk)
            time.sleep(0.2)
            race.admin_cancel()

    race.run(race.poll, lock_order_and_cancel, delay=delay)
    assert all(isinstance(e, OperationalError) for e in race.unexpected)
    race.check()
