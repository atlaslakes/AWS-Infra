"""Customer-facing responses for the endpoints Base44 shows to buyers.

Base44 displays the `error` text word for word, so every message here must be
a plain, professional sentence: no Stripe, ERPNext or Python wording. The
technical detail goes to CloudWatch Logs instead.
"""
import functools
import json
import logging
import traceback

import stripe

logger = logging.getLogger()
logger.setLevel(logging.INFO)

CONTACT = "Please contact your Karavan Imports representative."
GENERIC = ("We couldn't complete this request. Please try again. If the problem continues, "
           "please contact your Karavan Imports representative.")
ACCOUNT_NOT_FOUND = f"We couldn't find your account. {CONTACT}"
INVOICE_NOT_FOUND = f"We couldn't find this invoice. {CONTACT}"
INVOICE_PAID = "This invoice has already been paid."
NO_EMAIL_SAVE = f"We need an email address on your account before a payment method can be added. {CONTACT}"
NO_EMAIL_PAY = f"We need an email address on your account before an invoice can be paid online. {CONTACT}"
NOT_VERIFIED = "Your payment method could not be verified. Please try again or use a different payment method."
CARD_DECLINED = "Your payment method was declined. Please try a different payment method."


def respond(status, payload):
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(payload),
    }


def error(status, message):
    return respond(status, {"error": message})


def customer_facing(name):
    """Wraps a buyer-facing Lambda handler so an unexpected failure returns a
    readable message instead of API Gateway's bare "Internal Server Error".
    The full traceback is still logged."""
    def wrap(fn):
        @functools.wraps(fn)
        def handler(event, context):
            try:
                return fn(event, context)
            except stripe.CardError as e:
                # A decline comes from the customer's bank; Stripe's user_message
                # is written to be shown to the customer.
                logger.warning("%s: card error %s", name, e.code)
                return error(402, e.user_message or CARD_DECLINED)
            except Exception:
                logger.error("%s failed:\n%s", name, traceback.format_exc())
                return error(500, GENERIC)
        return handler
    return wrap
