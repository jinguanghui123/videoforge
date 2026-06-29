"""Billing controller — Paddle (Merchant of Record) integration.

Endpoints:
    POST /billing/checkout          Generate a Paddle checkout URL for a plan
    GET  /billing/subscription/{user_id}  Get current subscription for a user
    POST /billing/webhook           Receive Paddle webhook events (must be public)

Notes:
    - In sandbox mode, Paddle provides test API keys and test cards. Use sandbox URL.
    - Switch `paddle.environment` in config.toml between "sandbox" and "live".
    - Webhook signature verification uses Paddle's ed25519 public key (one per environment).
    - We persist subscriptions to storage/billing/subscriptions.json (single JSON file,
      fine for solo / small-scale; replace with a real DB before scaling).
"""

import hashlib
import hmac
import json
import os
import time
import uuid
from typing import Optional

import requests
from fastapi import Body, Path, Request
from loguru import logger
from pydantic import BaseModel, Field

from app.config import config
from app.controllers.v1.base import new_router
from app.models.exception import HttpException
from app.utils import utils

router = new_router()


# ---------- Plan → Paddle price_id mapping ----------
# These IDs come from your Paddle dashboard (one per currency + cycle).
# Update them after you create the products in Paddle.
PLAN_PRICES = {
    "pro_monthly":   {"usd": "pri_xxx_pmo", "cny": "pri_xxx_pmo_cny"},
    "pro_yearly":    {"usd": "pri_xxx_pyr", "cny": "pri_xxx_pyr_cny"},
    "team_monthly":  {"usd": "pri_xxx_tmo", "cny": "pri_xxx_tmo_cny"},
    "team_yearly":   {"usd": "pri_xxx_tyr", "cny": "pri_xxx_tyr_cny"},
}

PLAN_TO_TIER = {
    "free": {"tier": "free", "monthly_quota": 3, "max_resolution": "720p"},
    "pro_monthly":  {"tier": "pro",  "monthly_quota": 50,  "max_resolution": "1080p"},
    "pro_yearly":   {"tier": "pro",  "monthly_quota": 50,  "max_resolution": "1080p"},
    "team_monthly": {"tier": "team", "monthly_quota": 250, "max_resolution": "4k"},
    "team_yearly":  {"tier": "team", "monthly_quota": 250, "max_resolution": "4k"},
}

SUBSCRIPTIONS_FILE = os.path.join(utils.root_dir(), "storage", "billing", "subscriptions.json")


# ---------- Models ----------
class CheckoutRequest(BaseModel):
    user_id: str = Field(..., description="Anonymous user ID from localStorage")
    plan: str = Field(..., description="pro_monthly | pro_yearly | team_monthly | team_yearly")
    coupon: Optional[str] = None
    success_url: Optional[str] = None


# ---------- Persistence ----------
def _load_subscriptions() -> dict:
    if not os.path.exists(SUBSCRIPTIONS_FILE):
        return {}
    try:
        with open(SUBSCRIPTIONS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logger.warning(f"subscriptions file unreadable: {e}")
        return {}


def _save_subscriptions(data: dict):
    os.makedirs(os.path.dirname(SUBSCRIPTIONS_FILE), exist_ok=True)
    tmp = SUBSCRIPTIONS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, SUBSCRIPTIONS_FILE)


# ---------- Paddle API helpers ----------
def _paddle_base() -> str:
    env = (config.paddle or {}).get("environment", "sandbox")
    return "https://sandbox-api.paddle.com" if env == "sandbox" else "https://api.paddle.com"


def _paddle_key() -> str:
    key = (config.paddle or {}).get("api_key", "")
    if not key:
        raise HttpException(
            task_id="",
            status_code=500,
            message="Paddle API key not configured. Add [paddle] section to config.toml.",
        )
    return key


def _paddle_webhook_secret() -> str:
    return (config.paddle or {}).get("webhook_secret", "")


def _paddle_headers() -> dict:
    return {"Authorization": f"Bearer {_paddle_key()}", "Content-Type": "application/json"}


# ---------- Endpoints ----------
@router.post("/billing/checkout")
def create_checkout(body: CheckoutRequest):
    """Generate a Paddle Checkout URL for the given plan.

    Paddle hosts the actual payment page — we just generate a transaction
    and return the checkout URL. The frontend redirects to it.
    """
    plan_key = body.plan
    if plan_key not in PLAN_PRICES:
        raise HttpException(task_id="", status_code=400, message=f"Unknown plan: {plan_key}")

    currency = "usd"  # could be derived from Accept-Language / geo
    price_id = PLAN_PRICES[plan_key][currency]

    # If price_id still has the placeholder 'xxx', bail to a friendlier message.
    if "xxx" in price_id:
        raise HttpException(
            task_id="",
            status_code=503,
            message=(
                "Paddle price IDs not configured yet. "
                "Create the products in your Paddle dashboard and update PLAN_PRICES in "
                "app/controllers/v1/billing.py."
            ),
        )

    # Create a Paddle transaction (preview) and get its checkout URL.
    # Docs: https://developer.paddle.com/api-reference/transactions/create-transaction
    payload = {
        "items": [{"price_id": price_id, "quantity": 1}],
        "customer": {"id": None},  # let Paddle collect customer info on the checkout page
        "custom_data": {"user_id": body.user_id, "plan": plan_key},
        "collection_mode": "automatic",
    }
    if body.success_url:
        payload["checkout"] = {"url": body.success_url}

    try:
        r = requests.post(
            f"{_paddle_base()}/transactions",
            headers=_paddle_headers(),
            json=payload,
            timeout=15,
        )
        if r.status_code >= 400:
            logger.error(f"Paddle create-transaction failed: {r.status_code} {r.text[:500]}")
            raise HttpException(
                task_id="",
                status_code=502,
                message=f"Paddle error: {r.json().get('error', {}).get('message', r.text[:200])}",
            )
        data = r.json().get("data", {})
        checkout_url = (data.get("checkout") or {}).get("url")
        if not checkout_url:
            raise HttpException(task_id="", status_code=502, message="Paddle returned no checkout URL")
        return utils.get_response(200, {
            "checkout_url": checkout_url,
            "transaction_id": data.get("id"),
            "plan": plan_key,
        })
    except requests.RequestException as e:
        raise HttpException(task_id="", status_code=502, message=f"Paddle unreachable: {e}")


@router.get("/billing/subscription/{user_id}")
def get_subscription(user_id: str = Path(..., description="Anonymous user ID")):
    """Return the user's current subscription tier + quota."""
    data = _load_subscriptions()
    sub = data.get(user_id)
    if not sub:
        return utils.get_response(200, {
            "tier": "free",
            "monthly_quota": 3,
            "max_resolution": "720p",
            "status": "active",
        })
    plan_key = sub.get("plan", "free")
    tier_info = PLAN_TO_TIER.get(plan_key, PLAN_TO_TIER["free"])
    return utils.get_response(200, {
        "tier": tier_info["tier"],
        "monthly_quota": tier_info["monthly_quota"],
        "max_resolution": tier_info["max_resolution"],
        "status": sub.get("status", "active"),
        "plan": plan_key,
        "renews_at": sub.get("renews_at"),
        "paddle_subscription_id": sub.get("paddle_subscription_id"),
    })


@router.post("/billing/webhook")
async def paddle_webhook(request: Request):
    """Receive Paddle webhook events.

    Paddle sends signed webhooks. We verify the signature using the webhook
    secret in your Paddle dashboard, then update the local subscription state.

    Event types we care about:
        subscription.created   — record new subscription
        subscription.activated — mark active
        subscription.canceled  — mark canceled
        subscription.updated   — update plan/renews_at
        transaction.completed  — one-off payment recorded
    """
    raw = await request.body()
    secret = _paddle_webhook_secret()
    if not secret:
        logger.warning("Paddle webhook secret not configured — accepting unverified (dev only)")
        try:
            payload = json.loads(raw)
        except Exception:
            raise HttpException(task_id="", status_code=400, message="invalid json")
    else:
        # Paddle signs with HMAC-SHA256 of the raw body using the webhook secret.
        # Signature is in the X-Paddle-Signature header as "ts=...;h1=..."
        sig_header = request.headers.get("X-Paddle-Signature", "")
        if not _verify_paddle_signature(raw, sig_header, secret):
            logger.warning("Paddle webhook signature verification failed")
            raise HttpException(task_id="", status_code=401, message="invalid signature")
        try:
            payload = json.loads(raw)
        except Exception:
            raise HttpException(task_id="", status_code=400, message="invalid json")

    event_type = payload.get("event_type", "")
    data = payload.get("data", {})
    custom = data.get("custom_data") or {}
    user_id = custom.get("user_id")

    logger.info(f"Paddle webhook: {event_type} for user={user_id}")

    if not user_id:
        # Some events (e.g. payment-refunded) may not have custom_data; ignore.
        return utils.get_response(200, {"ignored": True, "reason": "no user_id"})

    subs = _load_subscriptions()

    if event_type in ("subscription.created", "subscription.activated", "subscription.updated"):
        plan_key = custom.get("plan", "pro_monthly")
        subs[user_id] = {
            "plan": plan_key,
            "status": "active" if event_type != "subscription.updated" else data.get("status", "active"),
            "paddle_subscription_id": data.get("id"),
            "renews_at": data.get("renews_at"),
            "updated_at": int(time.time()),
        }
        _save_subscriptions(subs)
    elif event_type == "subscription.canceled":
        if user_id in subs:
            subs[user_id]["status"] = "canceled"
            subs[user_id]["updated_at"] = int(time.time())
            _save_subscriptions(subs)

    return utils.get_response(200, {"processed": True, "event": event_type})


def _verify_paddle_signature(raw_body: bytes, sig_header: str, secret: str) -> bool:
    """Verify Paddle's HMAC-SHA256 webhook signature.

    Header format: 'ts=<unix_ts>;h1=<hex_digest>'
    Digest = HMAC-SHA256(secret, 'ts=<ts>' + raw_body_str)
    """
    try:
        parts = dict(p.split("=", 1) for p in sig_header.split(";"))
        ts = parts.get("ts", "")
        h1 = parts.get("h1", "")
        if not ts or not h1:
            return False
        signed_payload = f"{ts}.".encode() + raw_body if False else (ts + ".").encode() + raw_body
        # Paddle v2 uses ts + "." + body
        digest = hmac.new(secret.encode(), signed_payload, hashlib.sha256).hexdigest()
        return hmac.compare_digest(digest, h1)
    except Exception as e:
        logger.warning(f"signature verify error: {e}")
        return False


# ---------- Dev helper: anonymous user_id ----------
@router.post("/billing/user")
def create_anonymous_user():
    """Generate a fresh anonymous user_id for the client to store in localStorage.

    Replace with real auth before going to production.
    """
    user_id = "u_" + uuid.uuid4().hex[:16]
    return utils.get_response(200, {"user_id": user_id, "created_at": int(time.time())})
