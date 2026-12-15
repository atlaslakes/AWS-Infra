"""Offline tests for the warehouse card reader endpoints and the webhook's
handling of counter payments. No network: Stripe and ERPNext are fakes.

Run: python -m unittest discover -s payments/tests -v
"""
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lambdas"))

import stripe  # noqa: E402

from terminal_reader import handler as term  # noqa: E402
from stripe_webhook import handler as webhook  # noqa: E402

PIN = term.TERMINAL_API_VERSION


class Obj(dict):
    """Stands in for a StripeObject: attribute + dict access, to_dict()."""

    def __getattr__(self, k):
        try:
            return self[k]
        except KeyError as e:
            raise AttributeError(k) from e

    def to_dict(self):
        return dict(self)


class FakeStripe:
    def __init__(self, reader_status="online", reader_action=None, pi_status="requires_payment_method",
                 process_error=None):
        self.calls = []
        self.intents = {}
        self.reader = Obj(id="tmr_1", label="Warehouse S700", status=reader_status,
                          device_type="bbpos_wisepos_e", action=reader_action)
        outer = self

        class PaymentIntent:
            @staticmethod
            def create(**kw):
                outer.calls.append(("pi.create", kw))
                pi = Obj(id="pi_1", status=pi_status, amount=kw["amount"], metadata=kw["metadata"],
                         last_payment_error=None, latest_charge=None)
                outer.intents["pi_1"] = pi
                return pi

            @staticmethod
            def retrieve(pi_id, **kw):
                outer.calls.append(("pi.retrieve", kw))
                return outer.intents[pi_id]

            @staticmethod
            def cancel(pi_id, **kw):
                outer.calls.append(("pi.cancel", kw))
                outer.intents[pi_id]["status"] = "canceled"
                return outer.intents[pi_id]

        class Reader:
            @staticmethod
            def retrieve(reader_id, **kw):
                outer.calls.append(("reader.retrieve", kw))
                if reader_id != "tmr_1":
                    raise stripe.InvalidRequestError("No such reader", "id")
                return outer.reader

            @staticmethod
            def list(**kw):
                outer.calls.append(("reader.list", kw))
                return mock.Mock(auto_paging_iter=lambda: iter([outer.reader]))

            @staticmethod
            def process_payment_intent(reader_id, **kw):
                outer.calls.append(("reader.process", kw))
                if process_error:
                    raise process_error
                outer.reader["action"] = {"status": "in_progress", "type": "process_payment_intent",
                                          "process_payment_intent": {"payment_intent": kw["payment_intent"]}}

            @staticmethod
            def cancel_action(reader_id, **kw):
                outer.calls.append(("reader.cancel_action", kw))
                outer.reader["action"] = None

        self.PaymentIntent = PaymentIntent
        self.terminal = mock.Mock(Reader=Reader)


class FakeERP:
    def __init__(self, invoice=None, entries=()):
        self.invoice = invoice
        self.entries = list(entries)
        self.updates = []

    def get(self, doctype, name):
        return self.invoice if self.invoice and self.invoice["name"] == name else None

    def list(self, doctype, filters=None, fields=None, limit=100):
        return [{"name": e} for e in self.entries]

    def update(self, doctype, name, doc):
        self.updates.append((doctype, name, doc))


INVOICE = {"name": "ACC-SINV-2026-00389", "docstatus": 1, "outstanding_amount": 660.24,
           "currency": "USD", "customer": "Mashawi Grill INC"}


def call(path, body, client, erp):
    with mock.patch.object(term, "check_caller", return_value=None), \
         mock.patch.object(term, "stripe_config", return_value={"secret_key": "sk"}), \
         mock.patch.object(term, "erpnext_config", return_value={"url": "u", "api_key": "k", "api_secret": "s"}), \
         mock.patch.object(term, "get_stripe_client", return_value=client), \
         mock.patch.object(term, "ERPNextClient", return_value=erp):
        res = term.handler({"rawPath": path, "body": json.dumps(body)}, None)
    return res["statusCode"], json.loads(res["body"])


class ChargeTests(unittest.TestCase):
    def test_charges_outstanding_on_reader_with_pinned_version(self):
        client, erp = FakeStripe(), FakeERP(dict(INVOICE))
        code, body = call("/terminal/charge", {"invoice_name": INVOICE["name"], "reader_id": "tmr_1",
                                               "staff": "Omar", "attempt_id": "a1"}, client, erp)
        self.assertEqual(code, 200, body)
        self.assertEqual(body["state"], "waiting")
        create = next(kw for n, kw in client.calls if n == "pi.create")
        self.assertEqual(create["amount"], 66024)
        self.assertEqual(create["payment_method_types"], ["card_present"])
        self.assertEqual(create["metadata"]["invoice_name"], INVOICE["name"])
        self.assertEqual(create["metadata"]["channel"], "terminal")
        self.assertEqual(create["idempotency_key"], f"terminal:{INVOICE['name']}:66024:a1")
        # every Terminal call pins the API version that still accepts card_present
        self.assertTrue(all(kw.get("stripe_version") == PIN for n, kw in client.calls), client.calls)
        self.assertIn("reader.process", [n for n, _ in client.calls])
        self.assertEqual(erp.updates, [], "the charge endpoint never writes ERPNext")

    def test_partial_amount(self):
        client = FakeStripe()
        code, body = call("/terminal/charge", {"invoice_name": INVOICE["name"], "reader_id": "tmr_1",
                                               "amount": "100"}, client, FakeERP(dict(INVOICE)))
        self.assertEqual(code, 200, body)
        self.assertEqual(next(kw for n, kw in client.calls if n == "pi.create")["amount"], 10000)

    def test_refuses_more_than_owed(self):
        code, body = call("/terminal/charge", {"invoice_name": INVOICE["name"], "reader_id": "tmr_1",
                                               "amount": 700}, FakeStripe(), FakeERP(dict(INVOICE)))
        self.assertEqual(code, 400)
        self.assertIn("660.24", body["error"])

    def test_refuses_paid_invoice(self):
        code, body = call("/terminal/charge", {"invoice_name": INVOICE["name"], "reader_id": "tmr_1"},
                          FakeStripe(), FakeERP(dict(INVOICE, outstanding_amount=0)))
        self.assertEqual(code, 409)

    def test_refuses_draft_invoice(self):
        code, _ = call("/terminal/charge", {"invoice_name": INVOICE["name"], "reader_id": "tmr_1"},
                       FakeStripe(), FakeERP(dict(INVOICE, docstatus=0)))
        self.assertEqual(code, 404)

    def test_offline_reader(self):
        client = FakeStripe(reader_status="offline")
        code, body = call("/terminal/charge", {"invoice_name": INVOICE["name"], "reader_id": "tmr_1"},
                          client, FakeERP(dict(INVOICE)))
        self.assertEqual((code, body["error"]), (409, term.READER_OFFLINE))
        self.assertNotIn("pi.create", [n for n, _ in client.calls])

    def test_busy_reader(self):
        client = FakeStripe(reader_action={"status": "in_progress"})
        code, body = call("/terminal/charge", {"invoice_name": INVOICE["name"], "reader_id": "tmr_1"},
                          client, FakeERP(dict(INVOICE)))
        self.assertEqual((code, body["error"]), (409, term.READER_BUSY))

    def test_unknown_reader(self):
        code, body = call("/terminal/charge", {"invoice_name": INVOICE["name"], "reader_id": "tmr_other"},
                          FakeStripe(), FakeERP(dict(INVOICE)))
        self.assertEqual(code, 404)

    def test_reader_refuses_then_intent_cancelled(self):
        err = stripe.InvalidRequestError("busy", None, code="terminal_reader_busy")
        client = FakeStripe(process_error=err)
        code, body = call("/terminal/charge", {"invoice_name": INVOICE["name"], "reader_id": "tmr_1"},
                          client, FakeERP(dict(INVOICE)))
        self.assertEqual((code, body["error"]), (409, term.READER_BUSY))
        self.assertEqual(client.intents["pi_1"]["status"], "canceled")


class StatusAndCancelTests(unittest.TestCase):
    def _charged(self):
        client, erp = FakeStripe(), FakeERP(dict(INVOICE))
        call("/terminal/charge", {"invoice_name": INVOICE["name"], "reader_id": "tmr_1"}, client, erp)
        return client, erp

    def test_waiting(self):
        client, erp = self._charged()
        _, body = call("/terminal/status", {"payment_intent": "pi_1"}, client, erp)
        self.assertEqual(body["state"], "waiting")

    def test_succeeded_and_posted(self):
        client, _ = self._charged()
        client.intents["pi_1"]["status"] = "succeeded"
        client.intents["pi_1"]["latest_charge"] = {
            "payment_method_details": {"card_present": {"brand": "visa", "last4": "4242"}}}
        _, body = call("/terminal/status", {"payment_intent": "pi_1"}, client, FakeERP(dict(INVOICE), ["ACC-PAY-1"]))
        self.assertEqual((body["state"], body["payment_entry"]), ("succeeded", "ACC-PAY-1"))
        self.assertEqual(body["card"], {"brand": "visa", "last4": "4242"})

    def test_declined_on_reader(self):
        client, erp = self._charged()
        client.reader["action"] = {"status": "failed", "failure_message": "Card declined",
                                   "process_payment_intent": {"payment_intent": "pi_1"}}
        _, body = call("/terminal/status", {"payment_intent": "pi_1"}, client, erp)
        self.assertEqual((body["state"], body["message"]), ("failed", "Card declined"))

    def test_cancel(self):
        client, erp = self._charged()
        code, body = call("/terminal/cancel", {"payment_intent": "pi_1"}, client, erp)
        self.assertEqual((code, body["state"]), (200, "canceled"))
        self.assertIn("reader.cancel_action", [n for n, _ in client.calls])
        self.assertEqual(client.intents["pi_1"]["status"], "canceled")

    def test_cannot_cancel_approved(self):
        client, erp = self._charged()
        client.intents["pi_1"]["status"] = "succeeded"
        code, _ = call("/terminal/cancel", {"payment_intent": "pi_1"}, client, erp)
        self.assertEqual(code, 409)

    def test_status_refuses_non_terminal_intent(self):
        client, erp = self._charged()
        client.intents["pi_1"]["metadata"] = {"invoice_name": "x"}
        code, _ = call("/terminal/status", {"payment_intent": "pi_1"}, client, erp)
        self.assertEqual(code, 404)


class WebhookCounterPaymentTests(unittest.TestCase):
    def test_counter_decline_leaves_invoice_alone(self):
        erp = FakeERP(dict(INVOICE))
        res = webhook._handle_payment_failed(erp, {"id": "pi_1", "metadata": {
            "invoice_doctype": "Sales Invoice", "invoice_name": INVOICE["name"], "channel": "terminal"}})
        self.assertIn("terminal decline", res["body"])
        self.assertEqual(erp.updates, [])

    def test_counter_success_posts_entry_without_status_flag(self):
        erp = FakeERP(dict(INVOICE))
        with mock.patch.object(webhook, "_create_payment_entry", return_value="ACC-PAY-1") as create, \
             mock.patch.object(webhook, "_mode_of_payment", return_value="Card"):
            webhook._handle_payment_succeeded(None, erp, {
                "id": "pi_1", "amount": 10000, "created": 1765800000,
                "metadata": {"invoice_doctype": "Sales Invoice", "invoice_name": INVOICE["name"],
                             "channel": "terminal"}})
        self.assertEqual(create.call_args.args[3], 100.0)  # partial amount posted as charged
        self.assertEqual(erp.updates, [])


if __name__ == "__main__":
    unittest.main()
