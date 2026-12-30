"""
An in-memory XPay, which behaves as described in Nexi's docs:
https://ecommerce.nexi.it/specifiche-tecniche/apibackoffice/interrogazionedettaglioordine.html

It replaces `requests.post`, so all the plugin's code is executed for real, MACs included.
"""

import hashlib
import requests
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from urllib.parse import urlencode

STATUS = "situazioneOrdine"
CAPTURE = "contabilizza"
REFUND = "storna"

HELD = ("Autorizzato", "Contabilizzato")

# Status of the "dettaglio" object, when it differs from the one of the report
DETAIL_STATUS = {
    "Negato": "Autor. Negata",
    "Non Creato": "Non generato",
    "In Corso": "Pendente",
    "Rimborsato": "Contabilizzato",
}


@dataclass
class XPayAttempt:
    """A payment attempt of a transaction. Each one has its own report"""

    status: str
    amount: str
    operations: list = field(default_factory=list)


class FakeResponse:
    def __init__(self, data):
        self.data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self.data


class XPaySimulator:
    def __init__(self, alias: str, secret: str):
        self.alias = alias
        self.secret = secret
        self.transactions = {}
        self.calls = []
        self.urls = []
        # Requests with a wrong MAC or alias. It must always be empty
        self.invalid_requests = []
        # Failures to simulate
        self.offline = False
        self.refuse_captures = False
        self.refuse_refunds = False
        # None, "before" (XPay never got the request) or "after" (XPay did it, but the answer got lost)
        self.capture_timeout = None
        self.refund_timeout = None
        # Seconds needed by XPay to answer, used to overlap requests
        self.latency = 0
        # endpoint -> function, which can modify an already signed answer
        self.tamper = {}
        # endpoint -> function, called once while XPay is processing a request
        self.during = {}
        # Transaction code of the last request
        self.last_transaction = None
        self._lock = threading.RLock()
        self._clock = datetime(2026, 1, 1, 10, 0, 0)

    # --- Helpers ---

    def mac(self, pairs) -> str:
        data = "".join(f"{k}={v}" for k, v in pairs) + self.secret
        return hashlib.sha1(data.encode()).hexdigest()

    def _operation(self, attempt, operation, status):
        self._clock += timedelta(minutes=1)
        attempt.operations.append(
            {
                "tipoOperazione": operation,
                "stato": status,
                "dataOperazione": self._clock.strftime("%Y-%m-%d %H:%M:%S.0"),
            }
        )

    def attempts(self, transaction) -> list:
        return self.transactions.get(transaction, [])

    def status(self, transaction) -> str:
        return self.attempts(transaction)[-1].status

    def holds_money(self, transaction) -> bool:
        return any(a.status in HELD for a in self.attempts(transaction))

    def calls_to(self, endpoint) -> int:
        return self.calls.count(endpoint)

    # --- What the customer does on XPay's page ---

    def _customer_attempt(self, form, status) -> str:
        expected = self.mac((k, form[k]) for k in ("codTrans", "divisa", "importo"))
        assert form["mac"] == expected, "The redirect form has a wrong MAC"
        assert form["alias"] == self.alias
        self.transactions.setdefault(form["codTrans"], []).append(
            XPayAttempt(status, form["importo"])
        )
        return form["codTrans"]

    def signed_return_url(self, form, **overrides) -> str:
        """The url where XPay sends the customer after a payment"""
        params = {
            "codTrans": form["codTrans"],
            "esito": "OK",
            "importo": form["importo"],
            "divisa": "EUR",
            "data": "20260101",
            "orario": "100000",
            "codAut": "123456",
            **overrides,
        }
        return (
            form["url"] + "?" + urlencode({**params, "mac": self.mac(params.items())})
        )

    def failure_url(self, form) -> str:
        params = {
            "codTrans": form["codTrans"],
            "esito": "ANNULLO",
            "importo": form["importo"],
            "divisa": "EUR",
        }
        return form["url_back"] + "?" + urlencode(params)

    def authorize(self, form) -> str:
        self._customer_attempt(form, "Autorizzato")
        return self.signed_return_url(form)

    def deny(self, form) -> str:
        self._customer_attempt(form, "Negato")
        return self.failure_url(form)

    def leave_in_progress(self, form):
        self._customer_attempt(form, "In Corso")

    def set_attempts(self, transaction, *statuses, amount="2350"):
        """Prepares a transaction whose attempts already reached the given statuses"""
        attempts = self.transactions[transaction] = []
        for status in statuses:
            attempt = XPayAttempt(status, amount)
            if status in ("Contabilizzato", "Rimborsato", "Annullato"):
                attempt.status = "Autorizzato"
                if status != "Annullato":
                    self._capture(attempt)
                if status != "Contabilizzato":
                    self._refund(attempt)
            assert attempt.status == status
            attempts.append(attempt)

    # --- What Nexi, or an admin in Nexi's back office, does ---

    def _capture(self, attempt):
        attempt.status = "Contabilizzato"
        self._operation(attempt, "CONTAB.", "Contabilizzato")

    def _refund(self, attempt):
        attempt.status = (
            "Annullato" if attempt.status == "Autorizzato" else "Rimborsato"
        )
        self._operation(attempt, "STORNO", "Stornato")

    def midnight_capture(self):
        for attempts in self.transactions.values():
            for attempt in attempts:
                if attempt.status == "Autorizzato":
                    self._capture(attempt)

    def backoffice_refund(self, transaction):
        for attempt in self.attempts(transaction):
            if attempt.status in HELD:
                self._refund(attempt)

    # --- API ---

    def _report(self, transaction, attempt) -> dict:
        return {
            "codiceTransazione": transaction,
            "stato": attempt.status,
            "dataTransazione": "2026-01-01 10:00:00.0",
            "parametri": "descrizione=Ticket&foo=bar",
            "brand": "VISA",
            "codiceAutorizzazione": "123456",
            "divisa": "EUR",
            "importo": attempt.amount,
            "nazione": "ITA",
            "mail": "customer@example.org",
            "numeroMerchant": "1",
            "pan": "453997******0006",
            "scadenza": "203012",
            "tipoProdotto": "CONSUMER",
            "tipoTransazione": "VBV_FULL",
            "dettaglio": [
                {
                    "stato": DETAIL_STATUS.get(attempt.status, attempt.status),
                    "nome": "Mario",
                    "cognome": "Rossi",
                    "operazioni": [dict(op) for op in attempt.operations],
                }
            ],
        }

    def _check_request(self, endpoint, body):
        fields = ["apiKey", "codiceTransazione"]
        if endpoint != STATUS:
            fields += ["divisa", "importo"]
        fields.append("timeStamp")
        if body["mac"] != self.mac((k, body[k]) for k in fields):
            self.invalid_requests.append((endpoint, "mac"))
        if body["apiKey"] != self.alias:
            self.invalid_requests.append((endpoint, "alias"))

    def _process(self, endpoint, body) -> dict:
        transaction = body["codiceTransazione"]
        attempts = self.attempts(transaction)
        held = [a for a in attempts if a.status in HELD]
        authorized = [a for a in attempts if a.status == "Autorizzato"]

        if not attempts:
            return {"errore": {"codice": 2, "messaggio": "Ordine non trovato"}}

        if endpoint == STATUS:
            return {"report": [self._report(transaction, a) for a in attempts]}

        if endpoint == CAPTURE:
            if self.refuse_captures or not authorized:
                return {"errore": {"codice": 7, "messaggio": "Non contabilizzabile"}}
            self._capture(authorized[-1])
            return {}

        if endpoint == REFUND:
            if not held:
                return {"errore": {"codice": 7, "messaggio": "Non stornabile"}}
            if self.refuse_refunds:
                self._operation(held[-1], "STORNO", "Storno Negato")
                return {"errore": {"codice": 7, "messaggio": "Storno negato"}}
            self._refund(held[-1])
            return {}

        raise AssertionError(f"Unknown endpoint {endpoint}")

    def post(self, url, json=None, timeout=None):
        """Replaces requests.post"""
        assert timeout, "Requests without a timeout could block a worker forever"
        endpoint = url.rsplit("/", 1)[1]
        self.urls.append(url)
        with self._lock:
            self.calls.append(endpoint)
            self.last_transaction = json["codiceTransazione"]
            self._check_request(endpoint, json)
        if self.offline:
            raise requests.ConnectionError("XPay is offline")

        lost = {CAPTURE: self.capture_timeout, REFUND: self.refund_timeout}.get(
            endpoint
        )
        if lost == "before":
            raise requests.Timeout("XPay never got the request")

        # The status is read at the beginning, everything else happens in the middle
        if endpoint == STATUS:
            with self._lock:
                answer = self._process(endpoint, json)
            time.sleep(self.latency)
        else:
            time.sleep(self.latency / 2)
            with self._lock:
                answer = self._process(endpoint, json)
            time.sleep(self.latency / 2)

        action = self.during.pop(endpoint, None)
        if action:
            action()
        if lost == "after":
            raise requests.Timeout("XPay's answer got lost")

        answer = {
            "esito": "KO" if "errore" in answer else "OK",
            "idOperazione": "1",
            "timeStamp": int(time.time() * 1000),
            **answer,
        }
        answer["mac"] = self.mac(
            (k, answer[k]) for k in ("esito", "idOperazione", "timeStamp")
        )
        if endpoint in self.tamper:
            self.tamper[endpoint](answer)
        return FakeResponse(answer)
