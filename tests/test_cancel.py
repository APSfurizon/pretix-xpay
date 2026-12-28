"""Payments canceled by pretix: from the admin pages, or because the customer changes payment method"""

import pytest
from decimal import Decimal
from django_scopes import scopes_disabled
from helpers import (
    CANCELED,
    CONFIRMED,
    CREATED,
    FAILED,
    PENDING,
    REFUNDED,
    shows,
)
from pretix.base.models import OrderRefund
from pretix.base.payment import PaymentException
from xpay_simulator import CAPTURE, REFUND, STATUS

pytestmark = pytest.mark.django_db


def admin_cancels(shop, payment):
    client = shop.admin_client()
    url = f"/control/event/furizon/con/orders/{payment.order.code}/"
    response = client.post(f"{url}payments/{payment.pk}/cancel")
    assert response.status_code == 302
    return client.get(url).content.decode()


# --- Outcomes ---


def test_unknown_to_xpay(shop, xpay):
    payment = shop.new_payment()
    payment.cancel()
    assert payment.state == CANCELED
    assert xpay.calls == [STATUS]


@pytest.mark.parametrize("refunds_enabled", [True, False])
def test_authorized_is_released(shop, xpay, refunds_enabled):
    """The money was never taken, so this doesn't depend on the refund setting"""
    shop.setting(enable_refunds=refunds_enabled)
    payment = shop.new_payment().authorize()
    payment.cancel()
    assert payment.state == CANCELED
    assert xpay.status(payment.transaction) == "Annullato"

    shop.poll()
    assert payment.state == FAILED
    assert not payment.is_paid


@pytest.mark.parametrize("refunds_enabled", [True, False])
def test_captured_is_never_refunded(shop, xpay, mails, refunds_enabled):
    shop.setting(enable_refunds=refunds_enabled)
    payment = shop.new_payment().authorize()
    xpay.midnight_capture()
    payment.cancel()
    assert payment.state == CANCELED
    assert xpay.calls_to(REFUND) == 0
    assert payment.money_held
    assert mails.refund_needed == 1

    # The money is there, so until it's refunded by hand the payment is good
    shop.poll()
    assert payment.state == CONFIRMED
    assert payment.is_paid


@pytest.mark.parametrize("status", ["Negato", "Annullato", "Rimborsato", "Boh"])
def test_nothing_to_refund(shop, xpay, status):
    payment = shop.new_payment()
    xpay.set_attempts(payment.transaction, status)
    payment.cancel()
    assert payment.state == CANCELED
    assert xpay.calls == [STATUS]


def test_refund_refused(shop, xpay, mails):
    """The money is still there, so the payment stays open and the poller confirms it"""
    payment = shop.new_payment().authorize()
    xpay.refuse_refunds = True
    payment.cancel()
    assert payment.state == CREATED
    assert payment.money_held
    assert mails.refund_needed == 1

    shop.poll()
    assert payment.is_paid


@pytest.mark.parametrize("timeout,refunded", [("before", False), ("after", True)])
def test_refund_timeout(shop, xpay, mails, timeout, refunded):
    payment = shop.new_payment().authorize()
    xpay.refund_timeout = timeout
    payment.cancel()
    assert payment.state == CREATED
    assert mails.refund_needed == 1

    shop.poll()
    assert payment.money_held != refunded
    assert payment.is_paid != refunded


@pytest.mark.parametrize(
    "forged", [{"mac": "0" * 40}, {"idOperazione": "2"}, {"esito": "BOH"}]
)
def test_invalid_refund_answer(shop, xpay, mails, forged):
    """We can't be sure that the money was given back: the organizer is told to check"""
    payment = shop.new_payment().authorize()
    xpay.tamper[REFUND] = lambda answer: answer.update(forged)
    payment.cancel()
    assert payment.state == CREATED
    assert mails.refund_needed == 1

    # In this case it was really given back
    shop.poll()
    assert payment.state == FAILED
    assert not payment.is_paid


def test_xpay_offline(shop, xpay):
    payment = shop.new_payment().authorize()
    xpay.offline = True
    payment.cancel()
    assert payment.state == CREATED
    assert payment.money_held


@pytest.mark.parametrize("state", [CONFIRMED, REFUNDED, FAILED, CANCELED])
def test_finished_payments_cannot_be_canceled(shop, xpay, state):
    payment = shop.new_payment(state).authorize()
    with pytest.raises(PaymentException):
        payment.cancel()
    assert payment.state == state
    assert payment.money_held
    assert xpay.calls == []


def test_pending_payment_is_released(shop, xpay):
    """pretix doesn't let us cancel a pending payment, but the poller closes it"""
    payment = shop.new_payment(PENDING).authorize()
    payment.cancel()
    assert not payment.money_held
    payment.return_ok()
    assert not payment.is_paid
    shop.poll()
    assert payment.state == FAILED
    assert not payment.is_paid


# --- Admin pages ---


def test_admin_cancels_a_payment(shop, xpay):
    payment = shop.new_payment().authorize()
    page = admin_cancels(shop, payment)
    assert shows(page, "This payment has been canceled.")
    assert payment.state == CANCELED
    assert not payment.money_held


def test_admin_cancels_while_the_payment_gets_confirmed(shop, monkeypatch):
    """The admin must get a message, not an error 500"""
    from pretix.control.views.orders import OrderPaymentCancel

    payment = shop.new_payment().authorize()
    # pretix read the payment just before it was confirmed
    old = payment.db
    payment.return_ok()
    monkeypatch.setattr(OrderPaymentCancel, "payment", property(lambda self: old))

    page = admin_cancels(shop, payment)
    assert shows(page, "Payment is already confirmed")
    assert payment.state == CONFIRMED
    assert payment.is_paid
    assert payment.money_held


@pytest.mark.parametrize("state", [CREATED, CANCELED, FAILED, CONFIRMED])
def test_admin_page_shows_the_payment(shop, state):
    payment = shop.new_payment(state).authorize()
    payment.return_ok()
    response = shop.admin_client().get(
        f"/control/event/furizon/con/orders/{payment.order.code}/"
    )
    assert response.status_code == 200


# --- Payment method change ---


def test_customer_pays_again(shop, xpay):
    first = shop.new_payment().authorize()
    second = first.pay_again()
    assert first.state == CANCELED
    assert not first.money_held
    assert second.state == CREATED

    second.authorize().return_ok()
    shop.poll()
    assert (first.state, second.state) == (FAILED, CONFIRMED)
    assert second.is_paid


def test_customer_cannot_pay_twice_while_pending(shop, xpay):
    payment = shop.new_payment(PENDING).authorize()
    assert payment.pay_again() is None
    assert payment.state == PENDING
    assert payment.money_held
    assert xpay.calls == []


def test_customer_pays_the_old_attempt_after_changing_method(shop, xpay):
    """XPay's page was still open in another tab"""
    first = shop.new_payment()
    form = first.form
    first.pay_again()
    xpay.authorize(form)
    shop.poll()
    assert first.state == CONFIRMED
    assert first.is_paid
    assert first.money_held


# --- Refunds ---


def make_refund(payment, amount):
    with scopes_disabled():
        db = payment.db
        refund = db.order.refunds.create(
            payment=db,
            amount=amount,
            provider="xpay",
            source=OrderRefund.REFUND_SOURCE_ADMIN,
        )
        db.payment_provider.execute_refund(refund)
        return refund


@pytest.mark.parametrize("amount,state", [("23.50", REFUNDED), ("10.00", CONFIRMED)])
def test_refund(shop, xpay, amount, state):
    payment = shop.new_payment().authorize()
    payment.return_ok()
    refund = make_refund(payment, Decimal(amount))
    assert refund.state == OrderRefund.REFUND_STATE_DONE
    assert payment.state == state
    assert xpay.calls == [CAPTURE, REFUND]


@pytest.mark.parametrize("value", [False, None, "False"])
def test_refunds_disabled(shop, xpay, value):
    payment = shop.new_payment().authorize()
    payment.return_ok()
    if value is None:
        shop.event.settings.delete("payment_xpay_enable_refunds")
    else:
        shop.setting(enable_refunds=value)
    with pytest.raises(PaymentException):
        make_refund(payment, payment.db.amount)
    assert payment.state == CONFIRMED
    assert payment.money_held
    assert xpay.calls_to(REFUND) == 0


def refund_from_admin_page(shop, payment):
    client = shop.admin_client()
    url = f"/control/event/furizon/con/orders/{payment.order.code}/"
    response = client.post(
        f"{url}refund",
        {
            "start-partial_amount": "23.50",
            "start-mode": "full",
            "start-action": "do_nothing",
            f"refund-{payment.pk}": "23.50",
            "manual_state": "pending",
            "last_known_refund_id": 0,
            "perform": "on",
        },
    )
    assert response.status_code in (200, 302)
    with scopes_disabled():
        return payment.order.refunds.get()


def test_refund_from_the_admin_page(shop, xpay):
    payment = shop.new_payment().authorize()
    payment.return_ok()
    refund = refund_from_admin_page(shop, payment)
    assert refund.state == OrderRefund.REFUND_STATE_DONE
    assert payment.state == REFUNDED
    assert xpay.status(payment.transaction) == "Rimborsato"


@pytest.mark.parametrize(
    "problem", ["refused", "offline", "wrong mac", "unknown answer"]
)
def test_refund_problems_on_the_admin_page(shop, xpay, problem):
    """The admin must see an error (not an error 500), and the refund must result failed"""
    payment = shop.new_payment().authorize()
    payment.return_ok()
    if problem == "refused":
        xpay.refuse_refunds = True
    elif problem == "offline":
        xpay.offline = True
    elif problem == "wrong mac":
        xpay.tamper[REFUND] = lambda answer: answer.update(mac="0" * 40)
    else:
        xpay.tamper[REFUND] = lambda answer: answer.update(esito="BOH")
    refund = refund_from_admin_page(shop, payment)
    assert refund.state == OrderRefund.REFUND_STATE_FAILED
    assert payment.state == CONFIRMED


def test_refund_refused_by_xpay(shop, xpay):
    payment = shop.new_payment().authorize()
    payment.return_ok()
    xpay.refuse_refunds = True
    with pytest.raises(PaymentException):
        make_refund(payment, payment.db.amount)
    assert payment.state == CONFIRMED
    assert payment.money_held
