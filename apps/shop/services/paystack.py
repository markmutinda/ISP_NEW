"""Server-side Paystack hosted checkout and transaction verification."""
import hashlib
import hmac
import logging
import time
from decimal import Decimal

import requests
from django.conf import settings

logger = logging.getLogger(__name__)
TIMEOUT = (3.05, 15)
API = "https://api.paystack.co"


class PaystackError(Exception):
    """Safe payment setup/verification error."""


def _request(method, path, *, payload=None):
    secret = getattr(settings, "SHOP_PAYSTACK_SECRET_KEY", "")
    if not secret:
        raise PaystackError("Card payments are not configured yet. Please choose M-Pesa.")
    try:
        response = requests.request(
            method, f"{API}{path}", json=payload,
            headers={"Authorization": f"Bearer {secret}", "Accept": "application/json"},
            timeout=TIMEOUT,
        )
        data = response.json()
    except (requests.RequestException, ValueError) as exc:
        logger.warning("Paystack request failed: %s", exc)
        raise PaystackError("Could not reach the card payment provider. Please try again.")
    if not response.ok or not data.get("status"):
        logger.warning("Paystack API rejected request status=%s", response.status_code)
        raise PaystackError("Card payment could not be started. Please try again or choose M-Pesa.")
    return data.get("data") or {}


def minor_units(amount):
    return int((Decimal(str(amount)) * 100).quantize(Decimal("1")))


def initialize(order, callback_url):
    data = _request("POST", "/transaction/initialize", payload={
        "email": order.email,
        "amount": minor_units(order.total),
        "currency": order.currency,
        "reference": order.reference,
        "callback_url": callback_url,
        "metadata": {"order_reference": order.reference, "shop": "internetily"},
    })
    if not data.get("authorization_url") or data.get("reference") != order.reference:
        raise PaystackError("Paystack returned an invalid checkout response.")
    return data


def verify(reference):
    from urllib.parse import quote
    return _request("GET", f"/transaction/verify/{quote(str(reference), safe='')}")


def valid_webhook_signature(raw_body, headers):
    """Support current timestamped signing secrets and legacy x-paystack-signature."""
    current_secret = getattr(settings, "SHOP_PAYSTACK_WEBHOOK_SECRET", "")
    header = headers.get("Paystack-Signature", "")
    if current_secret and header:
        parts = [part.strip() for part in header.split(",")]
        timestamp = next((p[2:] for p in parts if p.startswith("t=")), "")
        signatures = [p[3:] for p in parts if p.startswith("v1=")]
        if timestamp.isdigit() and abs(int(time.time()) - int(timestamp)) <= 300:
            digest = hmac.new(current_secret.encode(), timestamp.encode() + b"." + raw_body, hashlib.sha512).hexdigest()
            if any(":" in signature and hmac.compare_digest(digest, signature.split(":", 1)[1]) for signature in signatures):
                return True

    # Paystack's legacy header is signed with the API secret key.
    legacy_secret = getattr(settings, "SHOP_PAYSTACK_SECRET_KEY", "")
    legacy = headers.get("x-paystack-signature", "")
    if legacy_secret and len(legacy) == 128:
        expected = hmac.new(legacy_secret.encode(), raw_body, hashlib.sha512).hexdigest()
        return hmac.compare_digest(expected, legacy)
    return False
