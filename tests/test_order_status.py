"""How XPay's answers are read"""

import pytest

from pretix_xpay.constants import (
    XPAY_REFUND_REFUSED,
    XPAY_RESULT_AUTHORIZED,
    XPAY_RESULT_CANCELED,
    XPAY_RESULT_CAPTURED,
    XPAY_RESULT_PENDING,
    XPAY_RESULT_REFUNDED,
)
from pretix_xpay.utils import OrderStatus

CODE = "TRANSACTION"


def op(kind, status, time="10:00:00.0", day="2026-01-01"):
    return {
        "tipoOperazione": kind,
        "stato": status,
        "dataOperazione": f"{day} {time}" if time else day,
    }


def report(status, detail=None, *operations, code=CODE):
    return {
        "codiceTransazione": code,
        "stato": status,
        "dettaglio": [{"stato": detail or status, "operazioni": list(operations)}],
    }


def status_of(*reports):
    return OrderStatus(CODE, {"esito": "OK", "report": list(reports)}).status


CAPTURED = op("CONTAB.", "Contabilizzato", "10:01:00.0")


@pytest.mark.parametrize(
    "result,group",
    [
        # Never paid
        (report("Non Creato", "Non generato"), XPAY_RESULT_CANCELED),
        (report("Negato", "Autor. Negata"), XPAY_RESULT_CANCELED),
        (report("In Corso", "Pendente"), XPAY_RESULT_PENDING),
        # Preauthorized
        (report("Autorizzato"), XPAY_RESULT_AUTHORIZED),
        (
            report("Annullato", "Autorizzato", op("STORNO", "Stornato")),
            XPAY_RESULT_CANCELED,
        ),
        (
            report("Autorizzato", None, op("STORNO", "In attesa di storno")),
            XPAY_RESULT_REFUNDED,
        ),
        (
            report("Autorizzato", None, op("CONTAB.", "In attesa di contab.")),
            XPAY_RESULT_CAPTURED,
        ),
        # Captured
        (report("Contabilizzato", None, CAPTURED), XPAY_RESULT_CAPTURED),
        (
            report("Contabilizzato Parz.", "Contabilizzato", CAPTURED),
            XPAY_RESULT_CAPTURED,
        ),
        (
            report(
                "Rimborsato",
                "Contabilizzato",
                CAPTURED,
                op("STORNO", "Stornato", "10:02:00.0"),
            ),
            XPAY_RESULT_REFUNDED,
        ),
        (
            report(
                "Contabilizzato",
                None,
                CAPTURED,
                op("STORNO", "In attesa di storno", "10:02:00.0"),
            ),
            XPAY_RESULT_REFUNDED,
        ),
    ],
)
def test_single_report(result, group):
    assert status_of(result) in group


@pytest.mark.xfail(
    strict=True,
    reason="Known: the status of the report is ignored if it's Rimborsato. Nexi's docs say that the refund is always listed",
)
def test_refunded_without_the_list_of_operations():
    assert status_of(report("Rimborsato", "Contabilizzato")) in XPAY_RESULT_REFUNDED


def test_the_order_of_the_operations_does_not_matter():
    refund = op("STORNO", "Stornato", "10:02:00.0")
    assert status_of(report("Rimborsato", "X", CAPTURED, refund)) == "Stornato"
    assert status_of(report("Rimborsato", "X", refund, CAPTURED)) == "Stornato"


@pytest.mark.parametrize("refused", XPAY_REFUND_REFUSED)
def test_refused_refunds_are_ignored(refused):
    refund = op("STORNO", refused, "10:05:00.0")
    assert status_of(report("Autorizzato", None, refund)) == "Autorizzato"
    assert (
        status_of(report("Contabilizzato", None, CAPTURED, refund)) == "Contabilizzato"
    )


def test_refund_refused_and_then_accepted():
    operations = [
        CAPTURED,
        op("STORNO", "Storno Negato", "10:02:00.0"),
        op("STORNO", "Stornato", "10:03:00.0"),
    ]
    assert status_of(report("Rimborsato", "X", *operations)) == "Stornato"


def test_invalid_capture_is_not_ignored():
    """'Non valido' means a refused refund only on a STORNO operation"""
    invalid = op("CONTAB.", "Non valido")
    assert status_of(report("Autorizzato", None, invalid)) in XPAY_RESULT_CANCELED


def test_operations_with_only_the_date():
    """Documented by Nexi, but in production there's always the time too"""
    capture = op("CONTAB.", "Contabilizzato", None, day="2026-01-01")
    refund = op("STORNO", "Stornato", None, day="2026-01-02")
    with pytest.raises(ValueError):
        status_of(report("Rimborsato", "Contabilizzato", capture, refund))


DENIED = report("Negato", "Autor. Negata")
RELEASED = report("Annullato", "Autorizzato", op("STORNO", "Stornato"))
GIVEN_BACK = report(
    "Rimborsato", "Contabilizzato", CAPTURED, op("STORNO", "Stornato", "10:02:00.0")
)
IN_PROGRESS = report("In Corso", "Pendente")
AUTHORIZED = report("Autorizzato")
TAKEN = report("Contabilizzato", None, CAPTURED)
UNKNOWN = report("Something new")


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    "best,others",
    [
        (TAKEN, [DENIED, RELEASED, GIVEN_BACK, AUTHORIZED, IN_PROGRESS, UNKNOWN]),
        (IN_PROGRESS, [DENIED, RELEASED, GIVEN_BACK, AUTHORIZED, UNKNOWN]),
        (AUTHORIZED, [DENIED, RELEASED, GIVEN_BACK, UNKNOWN]),
        (GIVEN_BACK, [DENIED, RELEASED, UNKNOWN]),
        (DENIED, [UNKNOWN]),
    ],
)
def test_the_best_attempt_wins(best, others, reverse):
    for other in others:
        reports = [best, other]
        if reverse:
            reports.reverse()
        assert status_of(*reports) == status_of(best)


def test_unknown_status():
    assert status_of(UNKNOWN) == "-"


def test_no_status_is_in_two_groups():
    groups = [
        XPAY_RESULT_AUTHORIZED,
        XPAY_RESULT_CAPTURED,
        XPAY_RESULT_PENDING,
        XPAY_RESULT_REFUNDED,
        XPAY_RESULT_CANCELED,
    ]
    everything = [status for group in groups for status in group]
    assert len(everything) == len(set(everything))


@pytest.mark.parametrize(
    "data",
    [
        None,
        {},
        {"esito": "KO"},
        {"esito": "OK"},
        {"esito": "OK", "report": []},
        {"esito": "OK", "report": "x"},
        {"esito": "OK", "report": [report("Autorizzato", code="ANOTHER")]},
        {"esito": "OK", "report": [{**AUTHORIZED, "dettaglio": []}]},
        {"esito": "OK", "report": [{**AUTHORIZED, "dettaglio": [{}]}]},
        {"esito": "OK", "report": [report("Autorizzato", None, {"stato": "X"})]},
    ],
)
def test_malformed_answers(data):
    """They must raise, instead of being read as something valid"""
    with pytest.raises(ValueError):
        OrderStatus(CODE, data)
