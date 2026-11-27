"""The panel must only send an explicitly confirmed, one-shot payment request."""
import os
import re
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Lock
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("SECRET_KEY", "fixture-only-" + "x" * 40)
DATA = tempfile.TemporaryDirectory(prefix="stockhawk-payment-test-")
os.environ["DATA_DIR"] = DATA.name

from fastapi.testclient import TestClient
from ovh import exceptions as oe
from sqlalchemy import delete

from app import order_payments as Pay
from app.db import SessionLocal, auto_migrate
from app.main import app, require_user
from app.models import AppSetting, User


class FakeOVH:
    def __init__(self):
        self.amount = 53.98
        self.account = "fixture-ovh"
        self.method_id = 12
        self.label = "Fixture VISA"
        self.balance = 65.00
        self.status = "notPaid"
        self.expiration = "2099-01-01T00:00:00Z"
        self.outcome = "submitted"
        self.barrier = None
        self.posts = []
        self.mu = Lock()
        self._session = SimpleNamespace(max_redirects=30)

    def get(self, path, **_):
        if path == "/me":
            return {"nichandle": self.account}
        if path == "/me/order/100":
            return {"orderId": 100, "expirationDate": self.expiration,
                    "priceWithTax": {"value": self.amount, "currencyCode": "EUR"}}
        if path == "/me/order/100/status":
            return self.status
        if path == "/me/order/100/paymentMethods":
            if self.barrier:
                self.barrier.wait(timeout=5)
            return {"registered": [self.method_id], "paymentMethods": [
                {"paymentMethodId": self.method_id, "paymentType": "CREDIT_CARD", "label": self.label, "status": "VALID"},
                {"paymentMethodId": 999, "paymentType": "PAYPAL", "status": "VALID"},
            ]}
        if path == "/me/order/100/availablePaymentMethod":
            return [{"id": self.method_id, "type": "CREDIT_CARD"}]
        if path == "/me/credit/balance":
            return ["fixture-balance"]
        if path == "/me/credit/balance/fixture-balance":
            return {"usable": True, "amount": {"value": self.balance, "currencyCode": "EUR"}}
        raise oe.ResourceNotFoundError(path)

    def post(self, path, **data):
        with self.mu:
            self.posts.append((path, data))
        if self.outcome == "unknown":
            raise TimeoutError()
        if self.outcome == "rejected":
            raise oe.BadParametersError("Fixture: rejected")


class OrderPaymentsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        auto_migrate()

    def setUp(self):
        with SessionLocal() as db:
            db.execute(delete(AppSetting))
            db.commit()
        self.c = FakeOVH()

    def quote(self, endpoint="ovh-eu"):
        return Pay.payment_quote(self.c, 1, endpoint, 100)

    def submit(self, token, selected="method:12", endpoint="ovh-eu", user=1):
        return Pay.submit_payment(self.c, user, endpoint, 100, token, selected)

    def test_amount_and_method_change(self):
        token = self.quote()["confirmation"]
        self.c.amount += 1
        with self.assertRaises(Pay.PaymentUnavailable):
            self.submit(token)
        self.c.amount = 53.98
        self.c.label = "Different card"
        with self.assertRaises(Pay.PaymentUnavailable):
            self.submit(token)
        self.assertEqual(self.c.posts, [])

    def test_foreign_owner_and_invalid_order(self):
        token = self.quote()["confirmation"]
        with self.assertRaises(Pay.PaymentUnavailable):
            self.submit(token, user=2)
        self.c.status = "cancelled"
        with self.assertRaises(Pay.PaymentUnavailable):
            self.submit(token)
        self.c.status = "notPaid"
        self.c.expiration = "2000-01-01T00:00:00Z"
        with self.assertRaises(Pay.PaymentUnavailable):
            self.submit(token)
        self.assertEqual(self.c.posts, [])

    def test_exact_payloads_and_available_balances(self):
        token = self.quote("ovh-us")["confirmation"]
        self.submit(token, endpoint="ovh-us")
        self.assertEqual(self.c.posts, [("/me/order/100/pay", {"paymentMethod": {"id": 12, "type": "CREDIT_CARD"}})])
        self.assertEqual(self.c._session.max_redirects, 0)
        self.c.balance = 1
        self.assertEqual([item["key"] for item in self.quote()["choices"]], ["method:12"])
        self.c.balance = 65
        self.submit(self.quote()["confirmation"], selected="balance:fixture-balance")
        self.assertEqual(self.c.posts[-1], ("/me/order/100/balance", {"balanceName": "fixture-balance"}))

    def test_timeout_is_durable_and_rejection_can_be_reviewed_again(self):
        token = self.quote()["confirmation"]
        self.c.outcome = "rejected"
        with self.assertRaises(Pay.PaymentUnavailable):
            self.submit(token)
        self.c.outcome = "unknown"
        with self.assertRaises(Pay.PaymentUnavailable):
            self.submit(self.quote()["confirmation"])
        with self.assertRaises(Pay.PaymentUnavailable):
            Pay.payment_quote(self.c, 2, "ovh-eu", 100)
        self.assertEqual(len(self.c.posts), 2)

    def test_concurrent_confirmation_sends_once(self):
        token = self.quote()["confirmation"]
        self.c.barrier = Barrier(2)

        def run():
            try:
                self.submit(token)
                return "submitted"
            except Pay.PaymentUnavailable:
                return "blocked"

        with ThreadPoolExecutor(max_workers=2) as executor:
            self.assertCountEqual(executor.map(lambda _: run(), range(2)), ["submitted", "blocked"])
        self.assertEqual(self.c.posts, [("/me/order/100/pay", {"paymentMethod": {"id": 12}})])

    def test_web_confirmation_requires_csrf_and_explicit_choice(self):
        app.dependency_overrides[require_user] = lambda: User(id=1, username="fixture", is_admin=True)
        self.addCleanup(app.dependency_overrides.pop, require_user)
        target = "/ovh/ovh-eu/orders/100/payment"
        with TestClient(app) as web, patch("app.main._ovh_account_client", return_value=self.c), patch("app.main.audit"):
            page = web.get(target)
            self.assertEqual(page.status_code, 200)
            csrf = re.search(r'name="csrf" value="([^"]+)"', page.text)[1]
            token = re.search(r'name="confirmation" value="([^"]+)"', page.text)[1]
            form = {"confirmation": token, "choice": "method:12"}
            headers = {"Origin": "http://testserver"}
            self.assertEqual(web.post(target, data={**form, "confirm": "yes"}, headers=headers).status_code, 400)
            self.assertEqual(web.post(target, data={**form, "csrf": csrf}, headers=headers).status_code, 400)
            self.assertFalse(self.c.posts)
            response = web.post(target, data={**form, "csrf": csrf, "confirm": "yes"}, headers=headers, follow_redirects=False)
            self.assertEqual(response.status_code, 303)
            self.assertEqual(response.headers["location"], "/ovh/ovh-eu/orders/100")
            self.assertEqual(len(self.c.posts), 1)


if __name__ == "__main__":
    unittest.main()
