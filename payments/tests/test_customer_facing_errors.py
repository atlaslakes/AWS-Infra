"""Offline tests: stale Stripe customer ids are replaced, and buyer-facing
endpoints return readable errors instead of a bare 500.

Run: python -m unittest discover -s payments/tests -v
"""
import json
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lambdas"))

import stripe  # noqa: E402

from common import responses as r  # noqa: E402
from common import stripe_client  # noqa: E402
from setup_intent import handler as setup_intent  # noqa: E402
from pay_now import handler as pay_now  # noqa: E402


def _missing(cid):
    return stripe.InvalidRequestError(f"No such customer: '{cid}'", "id", code="resource_missing")


class FakeStripe:

    def __init__(self, known=(), search_hit=None, setup_raises=None):
        self.known = set(known)
        self.created = []
        outer = self

        class Customer:
            @staticmethod
            def retrieve(cid):
                if cid not in outer.known:
                    raise _missing(cid)
                return SimpleNamespace(id=cid, deleted=False)

            @staticmethod
            def search(query, limit):
                return SimpleNamespace(data=[SimpleNamespace(id=search_hit)] if search_hit else [])

            @staticmethod
            def create(**kw):
                outer.created.append(kw)
                return SimpleNamespace(id="cus_new")

        class SetupIntent:
            @staticmethod
            def create(**kw):
                if setup_raises:
                    raise setup_raises
                return SimpleNamespace(client_secret=f"seti_secret_for_{kw['customer']}")

        self.Customer = Customer
        self.SetupIntent = SetupIntent


class FakeERP:
    def __init__(self, docs):
        self.docs = docs
        self.updates = []

    def get(self, doctype, name):
        return self.docs.get((doctype, name))

    def update(self, doctype, name, values):
        self.updates.append((doctype, name, values))


def _event(body):
    return {"body": json.dumps(body), "headers": {}}


class GetOrCreateCustomerTests(unittest.TestCase):
    def test_known_id_is_reused(self):
        client = FakeStripe(known={"cus_ok"})
        cid = stripe_client.get_or_create_customer(
            client, email="a@b.c", name="A", party_doctype="Customer", party_id="A",
            existing_customer_id="cus_ok")
        self.assertEqual(cid, "cus_ok")
        self.assertEqual(client.created, [])

    def test_unknown_id_is_replaced(self):
        client = FakeStripe(known=set())
        cid = stripe_client.get_or_create_customer(
            client, email="a@b.c", name="A", party_doctype="Customer", party_id="A",
            existing_customer_id="cus_from_old_account")
        self.assertEqual(cid, "cus_new")
        self.assertEqual(len(client.created), 1)

    def test_unknown_id_falls_back_to_metadata_search(self):
        client = FakeStripe(known=set(), search_hit="cus_found")
        cid = stripe_client.get_or_create_customer(
            client, email="a@b.c", name="A", party_doctype="Customer", party_id="A",
            existing_customer_id="cus_stale")
        self.assertEqual(cid, "cus_found")
        self.assertEqual(client.created, [])

    def test_other_stripe_errors_still_raise(self):
        client = FakeStripe()
        client.Customer.retrieve = staticmethod(
            lambda cid: (_ for _ in ()).throw(stripe.AuthenticationError("bad key")))
        with self.assertRaises(stripe.AuthenticationError):
            stripe_client.get_or_create_customer(
                client, email="a@b.c", name="A", party_doctype="Customer", party_id="A",
                existing_customer_id="cus_x")


class SetupIntentHandlerTests(unittest.TestCase):
    def _run(self, fake_stripe, erp, body=None):
        with mock.patch.object(setup_intent, "check_caller", return_value=None), \
             mock.patch.object(setup_intent, "stripe_config",
                               return_value={"secret_key": "k", "publishable_key": "pk_live_x"}), \
             mock.patch.object(setup_intent, "erpnext_config",
                               return_value={"url": "u", "api_key": "a", "api_secret": "s"}), \
             mock.patch.object(setup_intent, "get_stripe_client", return_value=fake_stripe), \
             mock.patch.object(setup_intent, "ERPNextClient", return_value=erp):
            res = setup_intent.handler(_event(body or {"party_doctype": "Customer", "party_id": "Atlas"}), None)
        return res["statusCode"], json.loads(res["body"])

    def test_stale_customer_id_recovers(self):
        erp = FakeERP({("Customer", "Atlas"): {"email_id": "a@b.c", "custom_stripe_customer_id": "cus_old"}})
        status, body = self._run(FakeStripe(known=set()), erp)
        self.assertEqual(status, 200)
        self.assertEqual(body["client_secret"], "seti_secret_for_cus_new")
        self.assertIn(("Customer", "Atlas", {"custom_stripe_customer_id": "cus_new"}), erp.updates)

    def test_no_email_message(self):
        erp = FakeERP({("Customer", "Atlas"): {"email_id": ""}})
        status, body = self._run(FakeStripe(), erp)
        self.assertEqual((status, body["error"]), (400, r.NO_EMAIL_SAVE))

    def test_missing_account_message(self):
        status, body = self._run(FakeStripe(), FakeERP({}))
        self.assertEqual((status, body["error"]), (404, r.ACCOUNT_NOT_FOUND))

    def test_unexpected_failure_is_readable(self):
        erp = FakeERP({("Customer", "Atlas"): {"email_id": "a@b.c", "custom_stripe_customer_id": "cus_ok"}})
        boom = stripe.APIConnectionError("network down")
        with self.assertLogs(level="ERROR"):
            status, body = self._run(FakeStripe(known={"cus_ok"}, setup_raises=boom), erp)
        self.assertEqual((status, body["error"]), (500, r.GENERIC))
        self.assertNotIn("Stripe", body["error"])


class PayNowHandlerTests(unittest.TestCase):
    def _run(self, erp):
        with mock.patch.object(pay_now, "check_caller", return_value=None), \
             mock.patch.object(pay_now, "erpnext_config",
                               return_value={"url": "u", "api_key": "a", "api_secret": "s"}), \
             mock.patch.object(pay_now, "ERPNextClient", return_value=erp):
            res = pay_now.handler(_event({"invoice_doctype": "Sales Invoice", "invoice_name": "INV-1"}), None)
        return res["statusCode"], json.loads(res["body"])

    def test_paid_invoice_message(self):
        erp = FakeERP({("Sales Invoice", "INV-1"): {"outstanding_amount": 0, "customer": "Atlas"}})
        self.assertEqual(self._run(erp), (400, {"error": r.INVOICE_PAID}))

    def test_missing_invoice_message(self):
        self.assertEqual(self._run(FakeERP({})), (404, {"error": r.INVOICE_NOT_FOUND}))


class DashboardManagedMethodsTests(unittest.TestCase):
    """Current Stripe API versions reject payment_method_types; the offered
    methods come from the Dashboard's payment method settings instead."""

    def test_setup_intent_omits_payment_method_types(self):
        seen = {}
        client = SimpleNamespace(SetupIntent=SimpleNamespace(create=lambda **kw: seen.update(kw)))
        stripe_client.create_setup_intent(client, customer_id="cus_1")
        self.assertNotIn("payment_method_types", seen)
        self.assertTrue(seen["automatic_payment_methods"]["enabled"])

    def test_payment_intent_omits_types_and_never_redirects(self):
        seen = {}
        client = SimpleNamespace(PaymentIntent=SimpleNamespace(create=lambda **kw: seen.update(kw)))
        stripe_client.create_payment_intent(
            client, customer_id="cus_1", amount_cents=100, currency="usd", metadata={},
            idempotency_key="k", payment_method_id="pm_1", off_session=True, confirm=True)
        self.assertNotIn("payment_method_types", seen)
        self.assertEqual(seen["automatic_payment_methods"], {"enabled": True, "allow_redirects": "never"})


class CardErrorTests(unittest.TestCase):
    @staticmethod
    def _declining(message):
        @r.customer_facing("t")
        def h(event, context):
            raise stripe.CardError(message, None, code="card_declined")
        return h({}, None)

    def test_card_decline_shows_bank_reason(self):
        res = self._declining("Your card was declined.")
        self.assertEqual(res["statusCode"], 402)
        self.assertEqual(json.loads(res["body"])["error"], "Your card was declined.")

    def test_card_decline_without_reason_uses_fallback(self):
        res = self._declining("")
        self.assertEqual(json.loads(res["body"])["error"], r.CARD_DECLINED)


if __name__ == "__main__":
    unittest.main()
