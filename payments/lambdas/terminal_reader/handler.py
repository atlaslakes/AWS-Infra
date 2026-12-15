"""Warehouse card reader (Stripe Terminal, server-driven: WisePOS E / S700).

Staff pick an open ERPNext Sales Invoice in the Base44 warehouse screen and
charge it on the counter reader. The reader takes its instructions from these
endpoints; nothing runs on the staff member's phone or iPad.

    POST /terminal/readers  {}                                   -> readers + online / busy
    POST /terminal/charge   {invoice_name, reader_id, amount?, staff?, attempt_id?}
    POST /terminal/status   {payment_intent, reader_id?}          -> waiting | succeeded | failed | canceled
    POST /terminal/cancel   {payment_intent, reader_id?}

Base44 gates these behind the staff permission `invoices.payments` and calls
them with the shared caller secret, like every other payments endpoint.

ERPNext is never written here. The Payment Entry is posted only by the
stripe-webhook Lambda on `payment_intent.succeeded` (idempotent on the
PaymentIntent id), the same as Pay Now. The invoice is identified by the
PaymentIntent metadata.

In-person payments: the account's default API version no longer accepts
`payment_method_types`, and payment method configurations don't offer
`card_present`, so every Terminal call pins TERMINAL_API_VERSION, which still
accepts `payment_method_types=["card_present"]`. Other endpoints are unaffected.
"""
import json
import logging
import os
import sys
import traceback
import uuid

sys.path.append(os.path.join(os.path.dirname(__file__), ".."))

import stripe  # noqa: E402

from common.auth import check_caller  # noqa: E402
from common.config import erpnext_config, stripe_config  # noqa: E402
from common.erpnext_client import ERPNextClient  # noqa: E402
from common.responses import error, respond  # noqa: E402
from common.stripe_client import get_stripe_client  # noqa: E402

logger = logging.getLogger()
logger.setLevel(logging.INFO)

TERMINAL_API_VERSION = "2025-09-30.clover"
MIN_CHARGE = 0.50  # Stripe's smallest USD card charge
_CANCELLABLE = {"requires_payment_method", "requires_confirmation", "requires_action", "requires_capture"}

READER_OFFLINE = "The card reader is offline. Check that it is on and connected to Wi-Fi, then try again."
READER_BUSY = "The card reader is busy with another payment. Finish or cancel it first."
READER_UNKNOWN = "That card reader isn't registered to Karavan Imports."


def _opts():
    return {"stripe_version": TERMINAL_API_VERSION}


def _reader_view(reader):
    action = reader.get("action") or {}
    busy = action.get("status") == "in_progress"
    return {
        "id": reader["id"],
        "label": reader.get("label") or reader["id"],
        "status": reader.get("status"),  # online | offline
        "device_type": reader.get("device_type"),
        "busy": busy,
        "payment_intent": ((action.get("process_payment_intent") or {}).get("payment_intent")) if busy else None,
    }


def _get_reader(client, reader_id):
    if not reader_id or not str(reader_id).startswith("tmr_"):
        return None
    try:
        return client.terminal.Reader.retrieve(reader_id, **_opts()).to_dict()
    except stripe.InvalidRequestError:
        return None


def _readers(client, erp, body):
    readers = client.terminal.Reader.list(limit=20, **_opts())
    return respond(200, {"readers": [_reader_view(r.to_dict()) for r in readers.auto_paging_iter()]})


def _charge(client, erp, body):
    invoice_name = (body.get("invoice_name") or "").strip()
    reader_id = (body.get("reader_id") or "").strip()
    staff = (body.get("staff") or "").strip()[:140]
    if not invoice_name:
        return error(400, "Choose an invoice to charge.")

    reader = _get_reader(client, reader_id)
    if reader is None:
        return error(404, READER_UNKNOWN)
    if reader.get("status") != "online":
        return error(409, READER_OFFLINE)
    if (reader.get("action") or {}).get("status") == "in_progress":
        return error(409, READER_BUSY)

    invoice = erp.get("Sales Invoice", invoice_name)
    if invoice is None or int(invoice.get("docstatus") or 0) != 1:
        return error(404, "That invoice isn't a submitted invoice in ERPNext.")
    outstanding = round(float(invoice.get("outstanding_amount") or 0), 2)
    if outstanding <= 0:
        return error(409, "This invoice is already paid.")

    raw_amount = body.get("amount")
    amount = outstanding if raw_amount in (None, "") else round(float(raw_amount), 2)
    if amount < MIN_CHARGE:
        return error(400, "The smallest card charge is $0.50.")
    if amount > outstanding + 0.005:
        return error(400, f"That is more than the ${outstanding:,.2f} still owed on this invoice.")

    currency = (invoice.get("currency") or "usd").lower()
    attempt = (body.get("attempt_id") or "").strip()[:64] or uuid.uuid4().hex
    payment_intent = client.PaymentIntent.create(
        amount=int(round(amount * 100)),
        currency=currency,
        payment_method_types=["card_present"],
        capture_method="automatic",
        description=f"Invoice {invoice_name}",
        metadata={
            # The webhook posts the Payment Entry from these two fields.
            "invoice_doctype": "Sales Invoice",
            "invoice_name": invoice_name,
            "customer": invoice.get("customer") or "",
            "channel": "terminal",
            "reader": reader_id,
            "staff": staff,
        },
        # A double tap on Charge reuses the same attempt instead of a second charge.
        idempotency_key=f"terminal:{invoice_name}:{int(round(amount * 100))}:{attempt}",
        **_opts(),
    )

    try:
        client.terminal.Reader.process_payment_intent(reader_id, payment_intent=payment_intent.id, **_opts())
    except stripe.StripeError as e:
        logger.warning("process_payment_intent failed for %s: %s", payment_intent.id, e)
        _cancel_intent(client, payment_intent.id)
        message = READER_BUSY if getattr(e, "code", "") == "terminal_reader_busy" else READER_OFFLINE
        return error(409, message)

    logger.info("terminal charge %s %s %.2f on %s by %s", invoice_name, payment_intent.id, amount, reader_id, staff)
    return respond(200, {
        "state": "waiting",
        "payment_intent": payment_intent.id,
        "invoice_name": invoice_name,
        "customer": invoice.get("customer"),
        "amount": amount,
        "outstanding": outstanding,
        "reader_id": reader_id,
        "message": "Waiting for the customer to tap, insert or swipe their card.",
    })


def _cancel_intent(client, payment_intent_id):
    try:
        pi = client.PaymentIntent.retrieve(payment_intent_id, **_opts()).to_dict()
        if pi["status"] in _CANCELLABLE:
            client.PaymentIntent.cancel(payment_intent_id, **_opts())
    except stripe.StripeError as e:
        logger.warning("could not cancel %s: %s", payment_intent_id, e)


def _posted_entry(erp, payment_intent_id):
    rows = erp.list("Payment Entry", filters=[["reference_no", "=", payment_intent_id], ["docstatus", "=", 1]],
                    fields=["name"], limit=1)
    return rows[0]["name"] if rows else None


def _status(client, erp, body):
    pi_id = (body.get("payment_intent") or "").strip()
    if not pi_id.startswith("pi_"):
        return error(400, "payment_intent is required")
    pi = client.PaymentIntent.retrieve(pi_id, expand=["latest_charge"], **_opts()).to_dict()
    metadata = pi.get("metadata") or {}
    if metadata.get("channel") != "terminal":
        return error(404, "That isn't a card reader payment.")
    reader_id = (body.get("reader_id") or metadata.get("reader") or "").strip()
    out = {
        "payment_intent": pi_id,
        "invoice_name": metadata.get("invoice_name"),
        "amount": pi["amount"] / 100.0,
    }

    if pi["status"] == "succeeded":
        entry = _posted_entry(erp, pi_id)
        out.update(state="succeeded", payment_entry=entry,
                   message="Payment approved." + ("" if entry else " Recording it on the invoice…"))
        charge = pi.get("latest_charge")
        card = charge if isinstance(charge, dict) else {}
        details = ((card.get("payment_method_details") or {}).get("card_present") or {})
        if details:
            out["card"] = {"brand": details.get("brand"), "last4": details.get("last4")}
        return respond(200, out)
    if pi["status"] == "canceled":
        out.update(state="canceled", message="The payment was cancelled. Nothing was charged.")
        return respond(200, out)

    reader = _get_reader(client, reader_id) if reader_id else None
    action = (reader or {}).get("action") or {}
    action_pi = (action.get("process_payment_intent") or {}).get("payment_intent")
    if action_pi == pi_id and action.get("status") == "in_progress":
        out.update(state="waiting", message="Waiting for the customer to tap, insert or swipe their card.")
        return respond(200, out)
    if action_pi == pi_id and action.get("status") == "failed":
        out.update(state="failed", message=action.get("failure_message") or "The card was declined.")
        return respond(200, out)

    last_error = pi.get("last_payment_error") or {}
    if last_error:
        out.update(state="failed", message=last_error.get("message") or "The card was declined.")
        return respond(200, out)
    if pi["status"] == "processing":
        out.update(state="waiting", message="Approving the payment…")
        return respond(200, out)
    out.update(state="failed", message="The reader stopped before the card was charged. Nothing was charged.")
    return respond(200, out)


def _cancel(client, erp, body):
    pi_id = (body.get("payment_intent") or "").strip()
    if not pi_id.startswith("pi_"):
        return error(400, "payment_intent is required")
    pi = client.PaymentIntent.retrieve(pi_id, **_opts()).to_dict()
    metadata = pi.get("metadata") or {}
    if metadata.get("channel") != "terminal":
        return error(404, "That isn't a card reader payment.")
    if pi["status"] == "succeeded":
        return error(409, "This payment was already approved and can't be cancelled here. Refund it instead.")

    reader_id = (body.get("reader_id") or metadata.get("reader") or "").strip()
    reader = _get_reader(client, reader_id) if reader_id else None
    action = (reader or {}).get("action") or {}
    if (action.get("process_payment_intent") or {}).get("payment_intent") == pi_id and action.get("status") == "in_progress":
        try:
            client.terminal.Reader.cancel_action(reader_id, **_opts())
        except stripe.StripeError as e:
            # The customer may already be mid-tap; the payment then completes and
            # the status call reports it.
            logger.warning("cancel_action on %s failed: %s", reader_id, e)
            return error(409, "The reader is finishing this payment and can't be stopped now. Check its status.")
    _cancel_intent(client, pi_id)
    return respond(200, {"state": "canceled", "payment_intent": pi_id,
                         "message": "The payment was cancelled. Nothing was charged."})


_ROUTES = {
    "/terminal/readers": _readers,
    "/terminal/charge": _charge,
    "/terminal/status": _status,
    "/terminal/cancel": _cancel,
}


def handler(event, context):
    deny = check_caller(event)
    if deny:
        return deny
    path = (event.get("rawPath") or "").rstrip("/")
    route = next((fn for suffix, fn in _ROUTES.items() if path.endswith(suffix)), None)
    if route is None:
        return error(404, "unknown route")
    try:
        body = json.loads(event.get("body") or "{}")
    except ValueError:
        return error(400, "invalid JSON body")

    try:
        client = get_stripe_client(stripe_config()["secret_key"])
        erp_cfg = erpnext_config()
        erp = ERPNextClient(erp_cfg["url"], erp_cfg["api_key"], erp_cfg["api_secret"])
        return route(client, erp, body)
    except stripe.StripeError as e:
        logger.error("terminal %s stripe error: %s", path, e)
        return error(502, "The card service didn't respond. Please try again.")
    except Exception:
        logger.error("terminal %s failed:\n%s", path, traceback.format_exc())
        return error(500, "Something went wrong. Please try again.")
