"""Complete purchases, starting from an empty cart and going through pretix's real pages"""

import pytest
from datetime import timedelta
from django.test import Client
from django.utils.timezone import now
from django_scopes import scopes_disabled
from helpers import (
    CANCELED,
    CONFIRMED,
    CREATED,
    FAILED,
    PENDING,
    PRICE,
    REFUNDED,
    Payment,
    shows,
)
from pretix.base.models import Order, OrderPayment, OrderRefund
from urllib.parse import urlsplit
from xpay_simulator import CAPTURE, REFUND, STATUS

pytestmark = pytest.mark.django_db


@pytest.fixture
def bought(shop, mails):
    """A customer who completed the checkout, and is now on the redirect page"""
    client = shop.client = Client()
    client.post("/furizon/con/cart/add", {f"item_{shop.item.pk}": "1"})
    response = client.get("/furizon/con/checkout/start", follow=True)
    url = response.request["PATH_INFO"]
    for _ in range(6):
        if "questions" in url:
            data = {
                "email": "customer@example.org",
                "email_repeat": "customer@example.org",
            }
        elif "payment" in url:
            data = {"payment": "xpay"}
        else:
            data = {}
        response = client.post(url, data)
        assert response.status_code == 302, url
        url = response["Location"]
        if "/order/" in url:
            url = client.get(url)["Location"]
        if "/xpay/redirect/" in url:
            break
    assert "/xpay/redirect/" in url
    with scopes_disabled():
        payment = Payment(shop, OrderPayment.objects.get().pk)
    assert urlsplit(url).path == urlsplit(payment.url("redirect")).path
    assert payment.state == CREATED
    assert not payment.is_paid
    mails.clear()
    return payment


def test_redirect_form(bought):
    form = bought.form
    assert form["importo"] == int(PRICE * 100)
    assert form["divisa"] == "EUR"
    assert form["TCONTAB"] == "D", "The money must be preauthorized, not captured"
    assert form["codTrans"] == bought.transaction


def test_customer_pays_and_comes_back(shop, xpay, mails, bought):
    bought.authorize()
    page = bought.return_ok()

    assert shows(page, "We successfully received your payment")
    assert bought.state == CONFIRMED
    assert bought.is_paid
    assert xpay.status(bought.transaction) == "Contabilizzato"
    assert xpay.calls == [CAPTURE]
    assert (mails.paid, mails.failed) == (1, 0)

    shop.poll()
    assert xpay.calls == [CAPTURE], "Confirmed payments must not be polled"


def test_ok_page_reloaded(xpay, mails, bought):
    bought.authorize()
    bought.return_ok()
    page = bought.return_ok()
    assert shows(page, "We successfully received your payment")
    assert bought.state == CONFIRMED
    assert xpay.calls == [CAPTURE]
    assert mails.paid == 1


def test_customer_is_denied_and_pays_again(shop, xpay, mails, bought):
    bought.deny()
    page = bought.return_ko()
    assert shows(page, "The payment has failed")
    assert bought.state == CANCELED
    assert not bought.is_paid

    second = bought.pay_again()
    assert second.transaction != bought.transaction
    second.authorize().return_ok()
    assert second.state == CONFIRMED
    assert second.is_paid

    shop.poll()
    assert bought.state == FAILED
    assert second.state == CONFIRMED
    assert (mails.paid, mails.failed) == (1, 0)


def test_customer_never_comes_back(shop, xpay, mails, bought):
    # He's still on XPay's page
    shop.poll()
    assert bought.state == CREATED

    bought.authorize()
    shop.poll()
    assert bought.state == CONFIRMED
    assert bought.is_paid
    assert xpay.status(bought.transaction) == "Contabilizzato"
    assert mails.paid == 1

    xpay.calls.clear()
    shop.poll()
    assert xpay.calls == []


def test_customer_never_comes_back_and_money_is_captured_at_midnight(
    shop, xpay, mails, bought
):
    bought.authorize()
    xpay.midnight_capture()
    shop.poll()
    assert bought.state == CONFIRMED
    assert bought.is_paid
    assert xpay.calls == [STATUS], "There's nothing left to capture"
    assert mails.paid == 1


def test_customer_paid_but_is_sent_to_the_ko_page(shop, xpay, mails, bought):
    """Nexi's bug which started everything"""
    bought.authorize()
    page = bought.return_ko()
    assert shows(page, "The payment has failed")
    assert bought.state == CANCELED
    assert bought.money_held, "The ko page must not refund"

    shop.poll()
    assert bought.state == CONFIRMED
    assert bought.is_paid
    assert xpay.calls == [STATUS, CAPTURE]


def test_payment_in_progress_then_completed(shop, xpay, mails, bought):
    xpay.leave_in_progress(bought.form)
    shop.poll()
    assert bought.state == PENDING

    xpay.attempts(bought.transaction)[0].status = "Autorizzato"
    shop.poll()
    assert bought.state == CONFIRMED
    assert bought.is_paid


def test_customer_never_pays(shop, xpay, mails, bought):
    shop.poll()
    assert bought.state == CREATED

    bought.set(age_minutes=60 * 24 * 8)
    shop.poll()
    assert bought.state == FAILED
    assert not bought.is_paid

    xpay.calls.clear()
    shop.poll()
    assert xpay.calls == [], "Failed payments must not be polled"


def test_two_payments_for_the_same_order(shop, xpay, bought):
    """The customer gets a wrong ko and pays again: both payments are kept, so that the order results overpaid"""
    bought.authorize()
    bought.return_ko()
    second = bought.pay_again()
    second.authorize().return_ok()
    shop.poll()
    assert bought.state == CONFIRMED
    assert second.state == CONFIRMED
    with scopes_disabled():
        assert bought.order.pending_sum == -PRICE


def test_refund_from_pretix(xpay, bought):
    bought.authorize().return_ok()
    with scopes_disabled():
        payment = bought.db
        refund = payment.order.refunds.create(
            payment=payment,
            amount=payment.amount,
            provider="xpay",
            source=OrderRefund.REFUND_SOURCE_ADMIN,
        )
        payment.payment_provider.execute_refund(refund)
        refund.refresh_from_db()
    assert refund.state == OrderRefund.REFUND_STATE_DONE
    assert bought.state == REFUNDED
    assert xpay.status(bought.transaction) == "Rimborsato"
    assert xpay.calls == [CAPTURE, REFUND]


def test_late_payment_of_a_sold_out_event(shop, xpay, mails, bought):
    bought.authorize()
    shop.sell_out(bought)
    bought.return_ok()
    assert not bought.is_paid
    assert not bought.money_held, "The money must be given back"
    shop.poll()
    assert bought.state == FAILED
    assert mails.paid == 0


def test_late_payment_when_there_are_still_tickets(shop, xpay, mails, bought):
    shop.event.settings.set("payment_term_accept_late", True)
    with scopes_disabled():
        Order.objects.filter(pk=bought.order_pk).update(
            status=Order.STATUS_EXPIRED, expires=now() - timedelta(days=1)
        )
    bought.authorize().return_ok()
    assert bought.state == CONFIRMED
    assert bought.is_paid
