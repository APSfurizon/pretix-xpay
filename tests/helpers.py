from datetime import timedelta
from decimal import Decimal
from django.core import mail as django_mail
from django.db import transaction
from django.test import Client
from django.utils.html import escape
from django.utils.timezone import now
from django_scopes import scopes_disabled
from pretix.base.models import (
    Event,
    Order,
    OrderPayment,
    Organizer,
    Team,
    User,
)
from pretix.multidomain.urlreverse import eventreverse
from urllib.parse import urlsplit
from xpay_simulator import XPaySimulator

from pretix_xpay.constants import HASH_TAG
from pretix_xpay.signals import poll_pending_payments
from pretix_xpay.utils import encode_order_id

ALIAS = "ALIAS_TEST"
MAC_SECRET = "a-very-secret-key"
TIMEOUT_MINUTES = 10080
PRICE = Decimal("23.50")

CREATED = OrderPayment.PAYMENT_STATE_CREATED
PENDING = OrderPayment.PAYMENT_STATE_PENDING
CANCELED = OrderPayment.PAYMENT_STATE_CANCELED
FAILED = OrderPayment.PAYMENT_STATE_FAILED
CONFIRMED = OrderPayment.PAYMENT_STATE_CONFIRMED
REFUNDED = OrderPayment.PAYMENT_STATE_REFUNDED


class Payment:
    """A pretix payment, together with everything that can happen to it"""

    def __init__(self, shop, pk):
        self.shop = shop
        self.pk = pk
        self.client = shop.client
        with scopes_disabled():
            payment = self.db
            self.order_pk = payment.order_id
            self.transaction = encode_order_id(
                payment, payment.order.event, payment.payment_provider
            )

    # --- State ---

    @property
    def db(self) -> OrderPayment:
        with scopes_disabled():
            return OrderPayment.objects.select_related("order__event").get(pk=self.pk)

    @property
    def order(self) -> Order:
        with scopes_disabled():
            return Order.objects.select_related("event").get(pk=self.order_pk)

    @property
    def state(self) -> str:
        return self.db.state

    @property
    def is_paid(self) -> bool:
        return self.order.status == Order.STATUS_PAID

    @property
    def money_held(self) -> bool:
        return self.shop.xpay.holds_money(self.transaction)

    def set(self, state=None, order_status=None, age_minutes=None):
        with scopes_disabled():
            if state:
                OrderPayment.objects.filter(pk=self.pk).update(state=state)
            if age_minutes is not None:
                OrderPayment.objects.filter(pk=self.pk).update(
                    created=now() - timedelta(minutes=age_minutes)
                )
            if order_status:
                Order.objects.filter(pk=self.order_pk).update(status=order_status)
        return self

    # --- Urls ---

    def url(self, name, **kwargs) -> str:
        with scopes_disabled():
            order = self.order
            return eventreverse(
                order.event,
                f"plugins:pretix_xpay:{name}",
                kwargs={
                    "order": order.code,
                    "payment": self.pk,
                    "hash": order.tagged_secret(HASH_TAG),
                    **kwargs,
                },
            )

    def order_url(self, name, **kwargs) -> str:
        with scopes_disabled():
            order = self.order
            return eventreverse(
                order.event,
                f"presale:event.{name}",
                kwargs={"order": order.code, "secret": order.secret, **kwargs},
            )

    # --- What the customer does ---

    def open(self, url):
        """Opens an url (also a full one, as given by XPay) and returns the raw response"""
        parts = urlsplit(url)
        return self.client.get(parts.path + (f"?{parts.query}" if parts.query else ""))

    def open_and_follow(self, url) -> str:
        """Opens an url and returns the page where the customer lands"""
        response = self.open(url)
        assert response.status_code == 302, response.status_code
        return self.open(response["Location"]).content.decode()

    @property
    def form(self) -> dict:
        """The parameters sent to XPay by the redirect page"""
        response = self.client.get(self.url("redirect"))
        assert response.status_code == 200
        return response.context["params"]

    @property
    def ok_url(self) -> str:
        return self.shop.xpay.signed_return_url(self.form)

    @property
    def ko_url(self) -> str:
        return self.shop.xpay.failure_url(self.form)

    def authorize(self):
        """The customer pays on XPay's page, but doesn't come back"""
        self.shop.xpay.authorize(self.form)
        return self

    def deny(self):
        self.shop.xpay.deny(self.form)
        return self

    def return_ok(self) -> str:
        return self.open_and_follow(self.ok_url)

    def return_ko(self) -> str:
        return self.open_and_follow(self.ko_url)

    def pay_again(self):
        """The customer goes back to the order and pays again: pretix cancels the old payment and creates a new one"""
        with scopes_disabled():
            known = set(self.order.payments.values_list("pk", flat=True))
        self.client.post(self.order_url("order.pay.change"), {"payment": "xpay"})
        with scopes_disabled():
            new = self.order.payments.exclude(pk__in=known).first()
        return Payment(self.shop, new.pk) if new else None

    # --- What pretix does ---

    def cancel(self):
        """What pretix does when an admin cancels a payment"""
        with scopes_disabled(), transaction.atomic():
            payment = self.db
            payment.payment_provider.cancel_payment(payment)


class Shop:
    def __init__(self):
        with scopes_disabled():
            organizer = Organizer.objects.create(name="Furizon", slug="furizon")
            self.event = Event.objects.create(
                organizer=organizer,
                name="Convention",
                slug="con",
                date_from=now() + timedelta(days=60),
                plugins="pretix_xpay",
                live=True,
            )
            self.item = self.event.items.create(name="Ticket", default_price=PRICE)
            self.quota = self.event.quotas.create(name="Tickets", size=1000)
            self.quota.items.add(self.item)
        self.event.settings.set("attendee_names_asked", False)
        self.setting(
            _enabled=True,
            alias_key=ALIAS,
            mac_secret_pass=MAC_SECRET,
            hash="sha1",
            order_id_salt="salt",
            poll_pending_timeout=TIMEOUT_MINUTES,
            enable_refunds=True,
            payment_error_email="admin@example.org",
        )
        self.xpay = XPaySimulator(ALIAS, MAC_SECRET)
        self.client = Client()

    def setting(self, **kwargs):
        for key, value in kwargs.items():
            self.event.settings.set(f"payment_xpay_{key}", value)

    def new_payment(
        self,
        state=CREATED,
        order_status=Order.STATUS_PENDING,
        age_minutes=5,
        amount=PRICE,
        provider="xpay",
    ) -> Payment:
        with scopes_disabled():
            order = Order.objects.create(
                code=f"XP{Order.objects.count():04d}",
                event=self.event,
                email="customer@example.org",
                locale="en",
                status=order_status,
                datetime=now(),
                expires=now() + timedelta(days=10),
                total=amount,
                sales_channel=self.event.organizer.sales_channels.get(identifier="web"),
            )
            order.positions.create(item=self.item, price=amount, positionid=1)
            payment = order.payments.create(
                provider=provider, state=state, amount=amount
            )
        return Payment(self, payment.pk).set(age_minutes=age_minutes)

    def poll(self):
        poll_pending_payments(None)

    def sell_out(self, payment):
        """The order expired, and in the meanwhile somebody else bought the last tickets"""
        self.event.settings.set("payment_term_accept_late", True)
        with scopes_disabled():
            self.quota.size = 0
            self.quota.save()
            Order.objects.filter(pk=payment.order_pk).update(
                status=Order.STATUS_EXPIRED, expires=now() - timedelta(days=1)
            )

    def admin_client(self) -> Client:
        with scopes_disabled():
            user = User.objects.create_user("admin@example.org", "admin")
            permissions = {
                f.name: True
                for f in Team._meta.get_fields()
                if f.name.startswith("can_")
                or f.name in ("all_event_permissions", "all_organizer_permissions")
            }
            team = Team.objects.create(
                organizer=self.event.organizer, all_events=True, **permissions
            )
            team.members.add(user)
        client = Client()
        client.login(email="admin@example.org", password="admin")
        return client


class Mails:
    def clear(self):
        django_mail.outbox.clear()

    @property
    def subjects(self) -> list:
        return [str(m.subject) for m in django_mail.outbox]

    def count(self, text) -> int:
        return sum(text in s for s in self.subjects)

    @property
    def paid(self) -> int:
        return self.count("Payment received")

    @property
    def failed(self) -> int:
        return self.count("Payment failed")

    @property
    def refund_needed(self) -> int:
        return self.count("Severe error in XPay")


def shows(page: str, message: str) -> bool:
    return escape(message) in page or message in page
