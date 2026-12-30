"""The ok and ko pages, where XPay sends the customer back"""

import pytest
import re
from django.test import Client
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
from pretix.base.models import OrderPayment
from urllib.parse import parse_qsl, urlencode, urlsplit
from xpay_simulator import CAPTURE, REFUND, STATUS

pytestmark = pytest.mark.django_db

SUCCESS = "We successfully received your payment"
FAILURE = "The payment has failed"
NOT_VALID = "we could not validate the payment result"
NOW_PENDING = "You payment is now pending"
UNFINISHED = [CREATED, PENDING, CANCELED, FAILED]


def change(url, **params) -> str:
    parts = urlsplit(url)
    query = {**dict(parse_qsl(parts.query)), **params}
    return f"{parts.path}?{urlencode(query)}"


def query_of(url) -> str:
    return urlsplit(url).query


# --- Ok page ---


@pytest.mark.parametrize("state", UNFINISHED)
def test_ok_confirms_and_captures(shop, xpay, mails, state):
    payment = shop.new_payment(state).authorize()
    page = payment.return_ok()
    assert shows(page, SUCCESS)
    assert payment.state == CONFIRMED
    assert payment.is_paid
    assert xpay.status(payment.transaction) == "Contabilizzato"
    assert mails.paid == 1


@pytest.mark.parametrize("state", UNFINISHED)
def test_ok_when_the_money_was_already_captured(shop, xpay, state):
    """Eg. the customer comes back after midnight"""
    payment = shop.new_payment(state).authorize()
    xpay.midnight_capture()
    payment.return_ok()
    shop.poll()
    assert payment.state == CONFIRMED
    assert payment.is_paid


@pytest.mark.parametrize("state", [CANCELED, FAILED])
def test_ok_when_already_captured_tells_the_customer_to_wait(shop, xpay, state):
    payment = shop.new_payment(state).authorize()
    xpay.midnight_capture()
    page = payment.return_ok()
    assert shows(page, NOW_PENDING)
    assert payment.state == PENDING


@pytest.mark.parametrize("state", UNFINISHED)
def test_ok_when_the_money_was_given_back(shop, xpay, state):
    payment = shop.new_payment(state).authorize()
    xpay.backoffice_refund(payment.transaction)
    page = payment.return_ok()
    assert not shows(page, SUCCESS)
    assert not payment.is_paid
    shop.poll()
    assert payment.state == FAILED
    assert not payment.is_paid


@pytest.mark.parametrize("state", UNFINISHED)
def test_ok_when_the_money_was_captured_and_given_back(shop, xpay, state):
    payment = shop.new_payment(state).authorize()
    xpay.midnight_capture()
    xpay.backoffice_refund(payment.transaction)
    payment.return_ok()
    assert not payment.is_paid
    shop.poll()
    assert payment.state == FAILED
    assert not payment.is_paid


@pytest.mark.parametrize("state", UNFINISHED)
def test_ok_capture_refused(shop, xpay, state):
    """No capture, no ticket"""
    payment = shop.new_payment(state).authorize()
    xpay.refuse_captures = True
    page = payment.return_ok()
    assert shows(page, FAILURE)
    assert not payment.is_paid
    assert payment.state == (FAILED if state == FAILED else CANCELED)


@pytest.mark.parametrize(
    "forged", [{"mac": "0" * 40}, {"idOperazione": "2"}, {"esito": "BOH"}]
)
def test_ok_with_an_invalid_capture_answer(shop, xpay, forged):
    """We can't trust the answer, so the poller has to check what really happened"""
    payment = shop.new_payment().authorize()
    xpay.tamper[CAPTURE] = lambda answer: answer.update(forged)
    payment.return_ok()
    assert payment.state == CANCELED
    assert not payment.is_paid

    xpay.tamper.clear()
    shop.poll()
    assert payment.state == CONFIRMED
    assert payment.is_paid


@pytest.mark.parametrize("state", [CANCELED, FAILED])
@pytest.mark.parametrize(
    "forged", [{"mac": "0" * 40}, {"idOperazione": "2"}, {"esito": "BOH"}]
)
def test_ok_with_an_invalid_status_answer(shop, xpay, state, forged):
    payment = shop.new_payment(state).authorize()
    xpay.tamper[STATUS] = lambda answer: answer.update(forged)
    payment.return_ok()
    assert payment.state == state
    assert not payment.is_paid


@pytest.mark.parametrize("timeout", ["before", "after"])
@pytest.mark.parametrize("state", [CREATED, PENDING, CANCELED])
def test_ok_capture_timeout(shop, xpay, state, timeout):
    """We don't know if XPay took the money: the poller has to find it out"""
    payment = shop.new_payment(state).authorize()
    xpay.capture_timeout = timeout
    payment.return_ok()
    assert not payment.is_paid
    assert payment.state in (CANCELED, PENDING)

    xpay.capture_timeout = None
    shop.poll()
    assert payment.state == CONFIRMED
    assert payment.is_paid
    assert xpay.status(payment.transaction) == "Contabilizzato"


@pytest.mark.parametrize("state", [CANCELED, FAILED])
def test_ok_when_xpay_cannot_tell_the_status(shop, xpay, state):
    payment = shop.new_payment(state).authorize()
    xpay.offline = True
    page = payment.return_ok()
    assert shows(page, FAILURE)
    assert not payment.is_paid
    assert payment.state == state

    xpay.offline = False
    payment.return_ok()
    assert payment.is_paid


@pytest.mark.parametrize("state", [CREATED, PENDING])
def test_ok_does_not_ask_the_status_of_an_open_payment(shop, xpay, state):
    payment = shop.new_payment(state).authorize()
    payment.return_ok()
    assert xpay.calls == [CAPTURE]


def test_ok_does_not_touch_a_refunded_payment(shop, xpay):
    payment = shop.new_payment().authorize()
    url = payment.ok_url
    payment.open(url)
    xpay.backoffice_refund(payment.transaction)
    payment.set(state=REFUNDED, order_status="c")
    payment.open(url)
    assert payment.state == REFUNDED
    assert payment.order.status == "c"


def test_ok_on_a_canceled_order_does_not_reactivate_it(shop, xpay):
    payment = shop.new_payment(order_status="c").authorize()
    payment.return_ok()
    assert payment.order.status == "c"
    assert payment.state == CONFIRMED, "The payment must be visible, to be refunded"


def test_ok_sold_out(shop, xpay, mails):
    payment = shop.new_payment().authorize()
    shop.sell_out(payment)
    page = payment.return_ok()
    assert shows(page, "A refund has been issued")
    assert not payment.is_paid
    assert xpay.status(payment.transaction) == "Annullato"
    shop.poll()
    assert payment.state == FAILED


def test_ok_sold_out_and_refund_refused(shop, xpay, mails):
    payment = shop.new_payment().authorize()
    shop.sell_out(payment)
    xpay.refuse_refunds = True
    payment.return_ok()
    assert not payment.is_paid
    assert payment.money_held
    assert mails.refund_needed == 1

    # The poller tries again, until it works
    xpay.refuse_refunds = False
    shop.poll()
    shop.poll()
    assert not payment.money_held
    assert not payment.is_paid


def test_ok_with_pending_result(shop, xpay):
    payment = shop.new_payment()
    form = payment.form
    xpay.leave_in_progress(form)
    page = payment.open_and_follow(xpay.signed_return_url(form, esito="PEN"))
    assert shows(page, NOW_PENDING)
    assert payment.state == PENDING
    assert xpay.calls == []


@pytest.mark.parametrize("result", ["KO", "ANNULLO", "ERRORE"])
def test_ok_page_with_failed_result(shop, xpay, result):
    payment = shop.new_payment().deny()
    page = payment.open_and_follow(xpay.signed_return_url(payment.form, esito=result))
    assert shows(page, FAILURE)
    assert payment.state == CANCELED
    assert not payment.is_paid


def test_ok_page_with_unknown_result(shop, xpay):
    payment = shop.new_payment().authorize()
    page = payment.open_and_follow(xpay.signed_return_url(payment.form, esito="BOH"))
    assert shows(page, "Unrecognized state")
    assert payment.state == CANCELED
    assert not payment.is_paid


def test_ok_capture_refused_does_not_thank_the_customer(shop, xpay):
    payment = shop.new_payment().authorize()
    xpay.refuse_captures = True
    response = payment.open(payment.ok_url)
    assert "paid=yes" not in response["Location"]


# --- Attacks on the ok page ---


@pytest.mark.parametrize("state", UNFINISHED)
def test_replay_on_another_order(shop, xpay, state):
    """Pay a cheap order and reuse its signed parameters to confirm another one"""
    cheap = shop.new_payment(amount=1).authorize()
    signed = query_of(cheap.ok_url)
    victim = shop.new_payment(state)

    page = victim.open_and_follow(victim.url("return", result="ok") + "?" + signed)
    assert shows(page, NOT_VALID)
    assert victim.state == state
    assert not victim.is_paid

    # The attempt doesn't prevent the real customer from paying
    victim.authorize().return_ok()
    assert victim.is_paid


def test_replay_on_another_payment_of_the_same_order(shop, xpay):
    first = shop.new_payment().authorize()
    signed = query_of(first.ok_url)
    second = first.pay_again()
    second.open(second.url("return", result="ok") + "?" + signed)
    assert second.state == CREATED
    assert not second.is_paid


def test_replay_changing_the_transaction_code(shop, xpay):
    cheap = shop.new_payment(amount=1).authorize()
    victim = shop.new_payment()
    url = victim.url("return", result="ok") + "?" + query_of(cheap.ok_url)
    victim.open(change(url, codTrans=victim.transaction))
    assert victim.state == CREATED
    assert not victim.is_paid


@pytest.mark.parametrize(
    "param,value",
    [
        ("mac", "0" * 40),
        ("mac", ""),
        ("importo", "1"),
        ("esito", "KO"),
        ("codTrans", "whatever"),
        ("data", "20200101"),
        ("codAut", "999999"),
    ],
)
def test_ok_with_modified_parameters(shop, xpay, param, value):
    payment = shop.new_payment().authorize()
    page = payment.open_and_follow(change(payment.ok_url, **{param: value}))
    assert shows(page, NOT_VALID)
    assert payment.state == CREATED
    assert not payment.is_paid
    assert xpay.calls == []


@pytest.mark.parametrize("captured", [False, True])
def test_ko_and_then_ok(shop, xpay, captured):
    """The ko page can't be used to get the money back and keep the ticket"""
    payment = shop.new_payment().authorize()
    if captured:
        xpay.midnight_capture()
    payment.return_ko()
    assert xpay.calls_to(REFUND) == 0
    payment.return_ok()
    shop.poll()
    assert payment.is_paid
    assert payment.money_held


def test_change_method_and_then_ok(shop, xpay):
    """Changing payment method gives the money back, so the old ok url must be useless"""
    payment = shop.new_payment().authorize()
    old_url = payment.ok_url
    payment.pay_again()
    assert not payment.money_held
    payment.open(old_url)
    assert payment.state == CANCELED
    assert not payment.is_paid
    shop.poll()
    assert payment.state == FAILED
    payment.open(old_url)
    assert payment.state == FAILED
    assert not payment.is_paid


# --- Ko page ---


@pytest.mark.parametrize("state", [CREATED, PENDING])
def test_ko_cancels(shop, xpay, mails, state):
    payment = shop.new_payment(state).deny()
    page = payment.return_ko()
    assert shows(page, FAILURE)
    assert payment.state == CANCELED
    assert xpay.calls == []
    assert mails.subjects == []


@pytest.mark.parametrize("state", [CONFIRMED, REFUNDED, FAILED, CANCELED])
def test_ko_does_not_touch_finished_payments(shop, xpay, state):
    payment = shop.new_payment(state, order_status="p").authorize()
    payment.return_ko()
    assert payment.state == state
    assert payment.order.status == "p"
    assert payment.money_held
    assert xpay.calls == []


def test_ko_keeps_the_previous_payment_info(shop, xpay):
    payment = shop.new_payment()
    with scopes_disabled():
        db = payment.db
        db.info_data = {"brand": "VISA"}
        db.save()
    payment.open(payment.ko_url)
    assert payment.db.info_data["brand"] == "VISA"
    assert payment.db.info_data["esito"] == "ANNULLO"


def test_ko_is_logged(shop):
    payment = shop.new_payment()
    payment.return_ko()
    with scopes_disabled():
        actions = [e.action_type for e in payment.order.all_logentries()]
    assert "pretix.event.order.payment.canceled" in actions


def test_unknown_result_page(shop, xpay):
    payment = shop.new_payment()
    payment.open(payment.url("return", result="whatever"))
    assert payment.state == CANCELED


@pytest.mark.parametrize(
    "junk",
    [
        {"data": "abc", "orario": "def"},
        {"data": "", "orario": ""},
        {"data": "99999999", "orario": "999999"},
        {"importo": "abc"},
        {"importo": "-1"},
        {"pan": "<script>", "scadenza_pan": "x"},
    ],
)
def test_junk_in_the_ko_url_does_not_break_the_admin_page(shop, junk):
    payment = shop.new_payment()
    payment.open(change(payment.ko_url, **junk))
    response = shop.admin_client().get(
        f"/control/event/furizon/con/orders/{payment.order.code}/"
    )
    assert response.status_code == 200
    assert "<script>" not in payment.db.payment_provider.payment_control_render(
        None, payment.db
    )


# --- Access ---


@pytest.mark.parametrize("name,result", [("redirect", None), ("return", "ok")])
def test_wrong_hash(shop, name, result):
    payment = shop.new_payment()
    kwargs = {"result": result} if result else {}
    url = payment.url(name, hash="0" * 40, **kwargs)
    assert Client().get(url).status_code == 404


def test_payment_of_another_order(shop):
    mine, other = shop.new_payment(), shop.new_payment()
    url = re.sub(rf"/{mine.pk}/ko", f"/{other.pk}/ko", mine.url("return", result="ko"))
    assert Client().get(url).status_code == 404
    assert other.state == CREATED


def test_payment_of_another_provider(shop):
    payment = shop.new_payment(provider="manual")
    with scopes_disabled():
        assert OrderPayment.objects.get(pk=payment.pk).provider == "manual"
    url = payment.url("return", result="ko")
    assert Client().get(url).status_code == 404
    assert payment.state == CREATED


def test_status_is_asked_only_when_needed(shop, xpay):
    payment = shop.new_payment(CANCELED).authorize()
    payment.return_ok()
    assert xpay.calls == [STATUS, CAPTURE]
