"""
Tries every possible sequence of events, and checks that the money and the orders always match.

By default it tries all the sequences of 2 events, all the ones of 3 events which start with a payment, and some long
random ones. It takes about a minute. To try all the ones with one more event (about 10 minutes):
    XPAY_SEQUENCE_LENGTH=3 py.test tests/test_sequences.py
"""

import itertools
import os
import pytest
import random
from django_scopes import scopes_disabled
from helpers import CANCELED, CONFIRMED, CREATED, FAILED, PENDING
from pretix.base.payment import PaymentException
from xpay_simulator import STATUS

pytestmark = pytest.mark.django_db

LENGTH = int(os.environ.get("XPAY_SEQUENCE_LENGTH", 2))
RANDOM_SEQUENCES = int(os.environ.get("XPAY_RANDOM_SEQUENCES", 150))
RANDOM_LENGTH = 12


class Story:
    """The story of an order. Each public method is something that can happen"""

    def __init__(self, shop):
        self.shop = shop
        self.xpay = shop.xpay
        self.xpay.transactions.clear()
        self.xpay.capture_timeout = None
        self.xpay.refuse_refunds = False
        self.first = shop.new_payment()
        self.form = self.first.form
        self.ok_url = None
        self.payments = [self.first]
        # The customer paid after the payment was already failed. These payments are lost if he doesn't come back
        self.paid_after_failure = False

    # --- Customer ---

    def customer_pays(self):
        if self.first.money_held:
            return  # XPay doesn't allow to pay twice
        self.paid_after_failure = self.first.state == FAILED
        self.ok_url = self.xpay.authorize(self.form)

    def customer_is_denied(self):
        if not self.first.money_held:
            self.xpay.deny(self.form)

    def customer_opens_ok(self):
        if self.ok_url:
            self.first.open(self.ok_url)

    def customer_opens_ko(self):
        self.first.open(self.xpay.failure_url(self.form))

    def customer_changes_method(self):
        new = self.first.pay_again()
        if new:
            self.payments.append(new)

    # --- Organizer ---

    def admin_cancels(self):
        try:
            self.first.cancel()
        except PaymentException:
            pass

    def backoffice_refund(self):
        # After the confirmation pretix can't know about it
        if self.first.state != CONFIRMED:
            self.xpay.backoffice_refund(self.first.transaction)

    # --- Time ---

    def poll(self):
        finished = {
            p.transaction for p in self.payments if p.state in (FAILED, CONFIRMED)
        }
        self.xpay.calls.clear()
        self.shop.poll()
        still_open = len(self.payments) - len(finished)
        assert self.xpay.calls_to(STATUS) <= still_open, "Finished payment polled"

    def midnight(self):
        self.xpay.midnight_capture()

    def timeout_expires(self):
        self.first.set(age_minutes=60 * 24 * 30)

    # --- Things that go wrong ---

    def capture_answer_gets_lost(self):
        self.xpay.capture_timeout = "after"

    def refund_gets_refused(self):
        self.xpay.refuse_refunds = True

    # --- Checks ---

    def check(self):
        """Must be true after each event"""
        if self.first.is_paid:
            assert any(p.money_held for p in self.payments), "PAID WITHOUT MONEY"
            assert any(p.state == CONFIRMED for p in self.payments)
        for payment in self.payments:
            if payment.state == CONFIRMED:
                assert payment.is_paid, "Confirmed, but the order isn't paid"
                assert payment.money_held, "Confirmed without money"

    def check_the_end(self):
        """Must be true when everything works again and the poller had the time to run"""
        self.xpay.capture_timeout = None
        self.xpay.refuse_refunds = False
        for _ in range(2):
            self.poll()
            self.check()
        if self.first.money_held and not self.paid_after_failure:
            assert self.first.state == CONFIRMED, "MONEY WITHOUT TICKET"
            assert self.first.is_paid
        if not self.first.money_held:
            assert self.first.state in (CREATED, PENDING, CANCELED, FAILED)
            assert not self.first.is_paid


EVENTS = [
    name
    for name, value in vars(Story).items()
    if callable(value) and not name.startswith(("_", "check"))
]


def play(shop, events):
    story = Story(shop)
    done = []
    try:
        for event in events:
            done.append(event)
            getattr(story, event)()
            story.check()
        done.append("(end)")
        story.check_the_end()
    except AssertionError as e:
        raise AssertionError(f"{e}\nAfter: {' -> '.join(done)}") from e
    finally:
        # Hides this story to the next ones
        with scopes_disabled():
            for payment in story.payments:
                payment.set(state=FAILED)


@pytest.mark.parametrize("first_event", EVENTS)
def test_every_sequence(shop, first_event):
    for others in itertools.product(EVENTS, repeat=LENGTH - 1):
        play(shop, (first_event, *others))


@pytest.mark.parametrize("second_event", EVENTS)
def test_every_sequence_after_paying(shop, second_event):
    """The most interesting ones: something happens after that the customer gave us the money"""
    for others in itertools.product(EVENTS, repeat=LENGTH - 1):
        play(shop, ("customer_pays", second_event, *others))


@pytest.mark.parametrize("seed", range(5))
def test_random_long_sequences(shop, seed):
    generator = random.Random(seed)
    for _ in range(RANDOM_SEQUENCES // 5):
        play(shop, generator.choices(EVENTS, k=RANDOM_LENGTH))
