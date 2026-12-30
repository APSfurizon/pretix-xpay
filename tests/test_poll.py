"""poll_pending_payments, which periodically asks XPay about the unfinished payments"""

import pytest
from django_scopes import scopes_disabled
from helpers import (
    CANCELED,
    CONFIRMED,
    CREATED,
    FAILED,
    PENDING,
    REFUNDED,
    TIMEOUT_MINUTES,
)
from pretix.base.models import OrderPayment
from xpay_simulator import CAPTURE, REFUND, STATUS

pytestmark = pytest.mark.django_db

POLLED = [CREATED, PENDING, CANCELED]
FINAL = [FAILED, CONFIRMED, REFUNDED]
YOUNG = 5
OLD = TIMEOUT_MINUTES + 5

PAID = ["Autorizzato", "Contabilizzato", "Contabilizzato Parz."]
LOST = ["Negato", "Non Creato", "Annullato", "Rimborsato"]


def set_xpay_status(payment, status):
    if status:
        payment.shop.xpay.set_attempts(payment.transaction, status)


def expected_state(state, status, age):
    if status in PAID:
        return CONFIRMED
    if status in LOST:
        return FAILED
    if status == "Something new":
        return state
    # XPay doesn't know the payment (None), or it's still in progress
    if age == OLD:
        return FAILED
    if status == "In Corso" and state == CREATED:
        return PENDING
    return state


@pytest.mark.parametrize("order_status", ["n", "e", "p", "c"])
@pytest.mark.parametrize("age", [YOUNG, OLD])
@pytest.mark.parametrize("status", [None, "In Corso", "Something new", *PAID, *LOST])
@pytest.mark.parametrize("state", POLLED)
def test_every_combination(shop, xpay, state, status, age, order_status):
    payment = shop.new_payment(state, order_status=order_status, age_minutes=age)
    # So that expired orders can be paid too
    shop.event.settings.set("payment_term_accept_late", True)
    set_xpay_status(payment, status)

    shop.poll()

    assert payment.state == expected_state(state, status, age)
    if status in PAID and order_status in ("n", "e", "p"):
        assert payment.order.status == "p"
    else:
        assert payment.order.status == order_status

    # Once a payment is finished, XPay isn't asked anymore
    xpay.calls.clear()
    shop.poll()
    if payment.state in FINAL:
        assert xpay.calls == []
    else:
        assert xpay.calls == [STATUS]


@pytest.mark.parametrize("age", [YOUNG, OLD])
@pytest.mark.parametrize("status", [None, "Autorizzato", "Contabilizzato", "Annullato"])
@pytest.mark.parametrize("state", FINAL)
def test_finished_payments_are_never_polled(shop, xpay, state, status, age):
    payment = shop.new_payment(state, age_minutes=age)
    set_xpay_status(payment, status)
    shop.poll()
    assert xpay.calls == []
    assert payment.state == state


# --- Timeout ---


@pytest.mark.parametrize("in_progress", [False, True])
@pytest.mark.parametrize(
    "setting,age,fails",
    [
        (60, 55, False),
        (60, 65, True),
        (TIMEOUT_MINUTES, 65, False),
        (TIMEOUT_MINUTES, TIMEOUT_MINUTES - 5, False),
        (TIMEOUT_MINUTES, TIMEOUT_MINUTES + 5, True),
        # If the setting is empty, 7 days are used
        (None, 10075, False),
        (None, 10085, True),
    ],
)
def test_timeout(shop, setting, age, fails, in_progress):
    if setting is None:
        shop.event.settings.delete("payment_xpay_poll_pending_timeout")
    else:
        shop.setting(poll_pending_timeout=setting)
    payment = shop.new_payment(PENDING, age_minutes=age)
    set_xpay_status(payment, "In Corso" if in_progress else None)
    shop.poll()
    assert payment.state == (FAILED if fails else PENDING)


@pytest.mark.parametrize("status", ["Autorizzato", "Contabilizzato"])
@pytest.mark.parametrize("state", POLLED)
def test_money_wins_over_the_timeout(shop, state, status):
    """However old it is, if XPay has the money the payment is good"""
    payment = shop.new_payment(state, age_minutes=OLD * 10)
    set_xpay_status(payment, status)
    shop.poll()
    assert payment.state == CONFIRMED


# --- Errors ---


@pytest.mark.parametrize("age", [YOUNG, OLD])
@pytest.mark.parametrize("state", POLLED)
def test_xpay_offline(shop, xpay, state, age):
    payment = shop.new_payment(state, age_minutes=age).authorize()
    xpay.offline = True
    shop.poll()
    assert payment.state == state

    xpay.offline = False
    shop.poll()
    assert payment.state == CONFIRMED


@pytest.mark.parametrize("state", POLLED)
def test_capture_refused(shop, xpay, mails, state):
    """No capture, no ticket"""
    payment = shop.new_payment(state).authorize()
    xpay.refuse_captures = True
    shop.poll()
    assert payment.state == state
    assert not payment.is_paid

    xpay.refuse_captures = False
    shop.poll()
    assert payment.state == CONFIRMED
    assert payment.is_paid


@pytest.mark.parametrize("timeout", ["before", "after"])
@pytest.mark.parametrize("state", POLLED)
def test_capture_timeout(shop, xpay, state, timeout):
    payment = shop.new_payment(state).authorize()
    xpay.capture_timeout = timeout
    shop.poll()
    assert not payment.is_paid

    xpay.capture_timeout = None
    shop.poll()
    assert payment.is_paid
    assert xpay.status(payment.transaction) == "Contabilizzato"


def test_an_error_does_not_stop_the_other_payments(shop, xpay):
    payments = [shop.new_payment().authorize() for _ in range(3)]
    # An answer that can't be parsed
    xpay.attempts(payments[1].transaction)[0].operations.append({"foo": "bar"})
    shop.poll()
    assert [p.state for p in payments] == [CONFIRMED, CREATED, CONFIRMED]


def poll_two_payments(shop, action):
    """
    Polls two payments, and calls the given action on the second one while XPay is answering about the first.
    The order in which the payments are polled isn't guaranteed, so we find it out while polling
    """
    payments = [shop.new_payment().authorize() for _ in range(2)]

    def during():
        payments.sort(key=lambda p: p.transaction != shop.xpay.last_transaction)
        action(payments[1])

    shop.xpay.during[STATUS] = during
    shop.poll()
    return payments


def test_payment_changed_while_polling_the_previous_ones(shop, xpay):
    """The list of payments is loaded at the beginning, so it can be old"""
    first, second = poll_two_payments(shop, lambda p: p.set(state=FAILED))
    assert first.state == CONFIRMED
    assert second.state == FAILED
    assert xpay.calls_to(STATUS) == 1


def test_payment_refunded_while_polling_the_previous_ones(shop, xpay):
    first, second = poll_two_payments(shop, lambda p: p.cancel())
    assert first.state == CONFIRMED
    assert second.state == FAILED
    assert not second.is_paid
    assert not second.money_held


@pytest.mark.parametrize("age", [YOUNG, OLD])
@pytest.mark.parametrize(
    "forged",
    [
        {"mac": "0" * 40},
        {"idOperazione": "2"},
        {"esito": "BOH"},
        # An error different from "order not found"
        {"esito": "KO", "errore": {"codice": 3, "messaggio": "Errore"}},
    ],
)
@pytest.mark.parametrize("state", POLLED)
def test_invalid_status_answer(shop, xpay, state, forged, age):
    """If we can't trust XPay's answer, nothing must change. Not even for old payments"""
    payment = shop.new_payment(state, age_minutes=age).authorize()
    xpay.tamper[STATUS] = lambda answer: answer.update(forged)
    shop.poll()
    assert payment.state == state
    assert not payment.is_paid
    assert xpay.calls == [STATUS]

    xpay.tamper.clear()
    shop.poll()
    assert payment.is_paid


def test_other_providers_are_ignored(shop, xpay):
    payment = shop.new_payment(provider="manual", age_minutes=OLD)
    shop.poll()
    assert payment.state == CREATED
    assert xpay.calls == []


def test_nothing_to_poll(shop, xpay):
    shop.poll()
    assert xpay.calls == []


# --- Attempts with the same transaction code ---


@pytest.mark.parametrize("state", POLLED)
@pytest.mark.parametrize(
    "attempts,paid",
    [
        (["Negato", "Autorizzato"], True),
        (["Negato", "Negato", "Contabilizzato"], True),
        (["Annullato", "Autorizzato"], True),
        (["Rimborsato", "Contabilizzato"], True),
        (["Autorizzato", "Negato"], True),
        (["Negato", "Negato"], False),
        (["Annullato", "Negato"], False),
        (["Rimborsato", "Annullato"], False),
    ],
)
def test_many_attempts(shop, xpay, state, attempts, paid):
    payment = shop.new_payment(state)
    xpay.set_attempts(payment.transaction, *attempts)
    shop.poll()
    assert payment.state == (CONFIRMED if paid else FAILED)
    assert payment.is_paid == paid


@pytest.mark.xfail(
    strict=True,
    reason="Known: a payment fails as soon as XPay says it's denied, without waiting for the timeout",
)
def test_second_attempt_after_the_first_was_polled(shop, xpay):
    """The first card is denied, the poller runs, and then the customer pays with another card and never comes back"""
    payment = shop.new_payment().deny()
    shop.poll()
    payment.authorize()
    shop.poll()
    assert payment.is_paid


def test_second_attempt_after_the_first_was_polled_with_ok_page(shop, xpay):
    """Same as before, but the customer comes back"""
    payment = shop.new_payment().deny()
    shop.poll()
    assert payment.state == FAILED
    payment.authorize().return_ok()
    assert payment.is_paid


# --- Sold out ---


@pytest.mark.parametrize("state", POLLED)
def test_sold_out_gives_the_money_back(shop, xpay, mails, state):
    payment = shop.new_payment(state).authorize()
    shop.sell_out(payment)
    shop.poll()
    assert not payment.is_paid
    assert not payment.money_held
    assert xpay.calls == [STATUS, REFUND]
    shop.poll()
    assert payment.state == FAILED
    assert mails.paid == 0


@pytest.mark.parametrize("state", POLLED)
def test_sold_out_when_already_captured(shop, xpay, mails, state):
    """A captured payment is never refunded automatically: the organizer is told to do it"""
    payment = shop.new_payment(state).authorize()
    xpay.midnight_capture()
    shop.sell_out(payment)
    shop.poll()
    assert not payment.is_paid
    assert payment.state == CONFIRMED
    assert payment.money_held
    assert xpay.calls == [STATUS]
    assert mails.refund_needed == 1


# --- Mails ---


@pytest.mark.parametrize(
    "state,order_status,mail",
    [
        (CREATED, "n", 1),
        (PENDING, "n", 1),
        (CANCELED, "n", 0),
        (CREATED, "e", 0),
        (CREATED, "p", 0),
        (CREATED, "c", 0),
    ],
)
def test_failure_mail(shop, mails, state, order_status, mail):
    shop.new_payment(state, order_status=order_status, age_minutes=OLD)
    shop.poll()
    shop.poll()
    assert mails.failed == mail


def test_payment_info_is_updated(shop):
    payment = shop.new_payment().authorize()
    shop.poll()
    info = payment.db.info_data
    assert info["codTrans"] == payment.transaction
    assert info["brand"] == "VISA"
    assert info["pan"] == "453997******0006"
    assert (info["nome"], info["cognome"]) == ("Mario", "Rossi")
    assert (info["data"], info["orario"]) == ("20260101", "100000")


def test_failed_payments_say_why(shop):
    payment = shop.new_payment(PENDING)
    shop.xpay.set_attempts(payment.transaction, "Annullato")
    shop.poll()
    assert payment.state == FAILED
    with scopes_disabled():
        assert OrderPayment.objects.get(pk=payment.pk).info_data["error"]


def test_capture_is_requested_once(shop, xpay):
    shop.new_payment().authorize()
    for _ in range(3):
        shop.poll()
    assert xpay.calls_to(CAPTURE) == 1
