"""Pluggable provider-agnostic adapter interface for non-profit sponsorship webhooks."""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone as dt_timezone
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import parse_qs

from django.utils.text import slugify

MAX_AMOUNT_CENTS = 2_147_483_647


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Non-standard JSON constant {token!r} is not permitted.")


def _loads_strict_json(raw_text: str) -> Any:
    return json.loads(raw_text, parse_constant=_reject_json_constant)


@dataclass
class NormalizedSponsorshipEvent:
    """Provider-agnostic sponsorship lifecycle event produced by a provider adapter."""

    provider: str
    event_id: str
    event_type: str
    action: str  # "activate" | "renew" | "cancel" | "expire" | "ignore"
    email: str = ""
    user_id_hint: str = ""
    external_id: str = ""
    amount_cents: int = 0
    currency: str = "EUR"
    tier_slug_hint: str = ""
    period_end: datetime | None = None
    raw_metadata: dict[str, Any] = field(default_factory=dict)


def _get_header(request, header_name: str, meta_key: str) -> str:
    """Read an HTTP header safely from either request.headers or request.META."""
    headers = getattr(request, "headers", None)
    if headers is not None:
        val = headers.get(header_name)
        if val:
            return str(val).strip()
    meta = getattr(request, "META", None) or {}
    val = meta.get(meta_key)
    return str(val).strip() if val else ""


def _verify_hmac_sha256(body: bytes, secret: str, signature_header: str) -> bool:
    """Verify an HMAC-SHA256 hex signature (optionally prefixed with 'sha256='), failing closed."""
    if not secret or not signature_header:
        return False
    provided = signature_header.strip()
    if provided.lower().startswith("sha256="):
        provided = provided[7:].strip()
    if not provided:
        return False
    expected = hmac.new(
        secret.encode("utf-8"),
        body,
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected.lower(), provided.lower())


def _parse_datetime(value: Any) -> datetime | None:
    """Parse an ISO-8601 string, Unix timestamp, or datetime into a UTC-aware datetime."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=dt_timezone.utc)
        return value.astimezone(dt_timezone.utc)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, float) and not math.isfinite(value):
            return None
        try:
            return datetime.fromtimestamp(float(value), tz=dt_timezone.utc)
        except (ValueError, OverflowError, OSError):
            return None
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        if raw.isdigit():
            try:
                return datetime.fromtimestamp(int(raw), tz=dt_timezone.utc)
            except (ValueError, OverflowError, OSError):
                return None
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            return None
        if dt.tzinfo is None:
            return dt.replace(tzinfo=dt_timezone.utc)
        return dt.astimezone(dt_timezone.utc)
    return None


def _decimal_major_to_cents(value: Any) -> int:
    """Convert a major-unit currency amount (e.g. '5.00' or 10) into integer cents."""
    if value is None or value == "" or isinstance(value, bool):
        return 0
    if isinstance(value, float) and not math.isfinite(value):
        return 0
    try:
        dec = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return 0
    if not dec.is_finite() or dec <= 0:
        return 0
    try:
        cents = int((dec * Decimal("100")).to_integral_value())
    except (InvalidOperation, ValueError, OverflowError):
        return 0
    return max(0, min(MAX_AMOUNT_CENTS, cents))


def _safe_int_cents(value: Any) -> int:
    """Convert an integer minor-unit amount safely, returning 0 if invalid."""
    if value is None or value == "" or isinstance(value, bool):
        return 0
    if isinstance(value, float) and not math.isfinite(value):
        return 0
    try:
        val = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, min(MAX_AMOUNT_CENTS, val))


class SponsorshipProviderAdapter(ABC):
    """Abstract base class for pluggable sponsorship webhook adapters."""

    code: str = ""
    label: str = ""

    def extract_payload(self, request) -> dict[str, Any]:
        """Parse the incoming HTTP request body into a JSON object dict."""
        raw_body = getattr(request, "body", b"") or b""
        if not raw_body:
            raise ValueError("Empty webhook request body.")
        try:
            data = _loads_strict_json(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise ValueError("Webhook request body is not valid JSON.") from exc
        if not isinstance(data, dict):
            raise ValueError("Webhook payload must be a JSON object.")
        return data

    @abstractmethod
    def verify_signature(self, request, secret: str) -> bool:
        """Verify authenticity of the incoming webhook request. MUST fail closed when secret is empty."""

    @abstractmethod
    def parse_event(self, request, payload: dict[str, Any]) -> NormalizedSponsorshipEvent:
        """Normalize a verified provider payload into a NormalizedSponsorshipEvent."""


class OpenCollectiveAdapter(SponsorshipProviderAdapter):
    """Adapter for Open Collective webhooks (non-profit fiscal host friendly)."""

    code = "opencollective"
    label = "Open Collective"

    def verify_signature(self, request, secret: str) -> bool:
        if not secret:
            return False
        sig = _get_header(
            request,
            "X-OpenCollective-Signature",
            "HTTP_X_OPENCOLLECTIVE_SIGNATURE",
        ) or _get_header(
            request,
            "X-Hub-Signature-256",
            "HTTP_X_HUB_SIGNATURE_256",
        )
        raw_body = getattr(request, "body", b"") or b""
        return _verify_hmac_sha256(raw_body, secret, sig)

    def parse_event(self, request, payload: dict[str, Any]) -> NormalizedSponsorshipEvent:
        del request
        event_type = str(payload.get("type") or "").strip()
        event_id = str(payload.get("id") or "").strip()
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        order = data.get("order") if isinstance(data.get("order"), dict) else {}
        member = data.get("member") if isinstance(data.get("member"), dict) else {}
        from_collective = (
            order.get("fromCollective")
            or data.get("fromCollective")
            or member.get("memberCollective")
            or {}
        )
        if not isinstance(from_collective, dict):
            from_collective = {}
        created_by_user = (
            order.get("createdByUser")
            if isinstance(order.get("createdByUser"), dict)
            else {}
        )
        tier = order.get("tier") or data.get("tier") or member.get("tier") or {}
        if not isinstance(tier, dict):
            tier = {}
        custom_data = order.get("data") or data.get("customData") or {}
        if not isinstance(custom_data, dict):
            custom_data = {}

        event_type_lower = event_type.lower()
        if event_type_lower == "collective.member.created":
            action = "activate"
        elif event_type_lower == "order.processed":
            action = "renew" if order.get("subscription") else "activate"
        elif event_type_lower in ("order.canceled", "order.cancelled", "subscription.canceled", "subscription.cancelled"):
            action = "cancel"
        elif event_type_lower in ("order.expired", "subscription.expired"):
            action = "expire"
        else:
            action = "ignore"

        email = str(
            from_collective.get("email")
            or created_by_user.get("email")
            or data.get("email")
            or payload.get("email")
            or ""
        ).strip()

        user_id_hint = str(
            custom_data.get("user_id")
            or custom_data.get("userId")
            or data.get("user_id")
            or ""
        ).strip()

        external_id = str(
            order.get("subscriptionId")
            or order.get("id")
            or member.get("id")
            or data.get("id")
            or ""
        ).strip()

        amount_raw = order.get("totalAmount")
        if amount_raw is None:
            amount_raw = data.get("amount")
        if isinstance(amount_raw, dict):
            if "valueInCents" in amount_raw:
                amount_cents = _safe_int_cents(amount_raw.get("valueInCents"))
            else:
                amount_cents = _decimal_major_to_cents(amount_raw.get("value"))
        else:
            amount_cents = _safe_int_cents(amount_raw)

        currency = (
            str(
                order.get("currency")
                or (amount_raw.get("currency") if isinstance(amount_raw, dict) else "")
                or data.get("currency")
                or "EUR"
            )
            .strip()
            .upper()[:8]
        ) or "EUR"

        tier_hint_raw = str(tier.get("slug") or tier.get("name") or "").strip()
        tier_slug_hint = slugify(tier_hint_raw) if tier_hint_raw else ""

        period_end = _parse_datetime(
            order.get("nextChargeDate")
            or data.get("currentPeriodEnd")
            or data.get("period_end")
        )

        return NormalizedSponsorshipEvent(
            provider=self.code,
            event_id=event_id,
            event_type=event_type,
            action=action,
            email=email,
            user_id_hint=user_id_hint,
            external_id=external_id,
            amount_cents=amount_cents,
            currency=currency or "EUR",
            tier_slug_hint=tier_slug_hint,
            period_end=period_end,
            raw_metadata={
                "collective_slug": str(from_collective.get("slug") or ""),
                "order_id": str(order.get("id") or ""),
                "tier_name": str(tier.get("name") or ""),
            },
        )


class StripeAdapter(SponsorshipProviderAdapter):
    """Adapter for Stripe webhooks with Stripe-Signature v1 HMAC-SHA256 & 300s replay guard."""

    code = "stripe"
    label = "Stripe"
    TOLERANCE_SECONDS = 300

    def verify_signature(self, request, secret: str) -> bool:
        if not secret:
            return False
        sig_header = _get_header(request, "Stripe-Signature", "HTTP_STRIPE_SIGNATURE")
        if not sig_header:
            return False

        timestamp_str = ""
        v1_signatures: list[str] = []
        for part in sig_header.split(","):
            piece = part.strip()
            if "=" not in piece:
                continue
            key, value = piece.split("=", 1)
            key = key.strip()
            value = value.strip()
            if key == "t" and not timestamp_str:
                timestamp_str = value
            elif key == "v1" and value:
                v1_signatures.append(value)

        if not timestamp_str or not v1_signatures:
            return False

        try:
            timestamp_int = int(timestamp_str)
        except ValueError:
            return False

        if abs(int(time.time()) - timestamp_int) > self.TOLERANCE_SECONDS:
            return False

        raw_body = getattr(request, "body", b"") or b""
        signed_payload = f"{timestamp_str}.".encode("utf-8") + raw_body
        expected = hmac.new(
            secret.encode("utf-8"),
            signed_payload,
            hashlib.sha256,
        ).hexdigest()

        return any(
            hmac.compare_digest(expected.lower(), candidate.lower())
            for candidate in v1_signatures
        )

    def parse_event(self, request, payload: dict[str, Any]) -> NormalizedSponsorshipEvent:
        del request
        event_id = str(payload.get("id") or "").strip()
        event_type = str(payload.get("type") or "").strip()
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        obj = data.get("object") if isinstance(data.get("object"), dict) else {}
        metadata = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}
        customer_details = (
            obj.get("customer_details")
            if isinstance(obj.get("customer_details"), dict)
            else {}
        )
        subscription_details = (
            obj.get("subscription_details")
            if isinstance(obj.get("subscription_details"), dict)
            else {}
        )
        sub_meta = (
            subscription_details.get("metadata")
            if isinstance(subscription_details.get("metadata"), dict)
            else {}
        )
        merged_meta = {**sub_meta, **metadata}

        lines = obj.get("lines") if isinstance(obj.get("lines"), dict) else {}
        line_items = lines.get("data") if isinstance(lines.get("data"), list) else []
        first_line = line_items[0] if line_items and isinstance(line_items[0], dict) else {}
        first_line_meta = (
            first_line.get("metadata")
            if isinstance(first_line.get("metadata"), dict)
            else {}
        )
        merged_meta = {**first_line_meta, **merged_meta}

        if event_type == "checkout.session.completed":
            action = "activate"
        elif event_type == "invoice.paid":
            action = "renew"
        elif event_type == "customer.subscription.deleted":
            action = "cancel"
        elif event_type == "customer.subscription.updated":
            status = str(obj.get("status") or "").lower()
            if status in ("active", "trialing"):
                action = "renew"
            elif status in ("canceled", "unpaid"):
                action = "cancel"
            elif status == "incomplete_expired":
                action = "expire"
            else:
                action = "ignore"
        else:
            action = "ignore"

        email = str(
            obj.get("customer_email")
            or customer_details.get("email")
            or merged_meta.get("email")
            or ""
        ).strip()

        user_id_hint = str(
            obj.get("client_reference_id")
            or merged_meta.get("user_id")
            or merged_meta.get("virtual_pipe_organ_user_id")
            or ""
        ).strip()

        external_id = str(obj.get("subscription") or obj.get("id") or "").strip()

        plan = obj.get("plan") if isinstance(obj.get("plan"), dict) else {}
        amount_cents = (
            _safe_int_cents(obj.get("amount_total"))
            or _safe_int_cents(obj.get("amount_paid"))
            or _safe_int_cents(plan.get("amount"))
            or _safe_int_cents(first_line.get("amount"))
        )

        currency = (
            str(
                obj.get("currency")
                or plan.get("currency")
                or first_line.get("currency")
                or "EUR"
            )
            .strip()
            .upper()[:8]
        ) or "EUR"

        tier_hint_raw = str(
            merged_meta.get("tier_slug") or merged_meta.get("tier") or ""
        ).strip()
        tier_slug_hint = slugify(tier_hint_raw) if tier_hint_raw else ""

        first_line_period = (
            first_line.get("period")
            if isinstance(first_line.get("period"), dict)
            else {}
        )
        period_end = _parse_datetime(
            obj.get("current_period_end") or first_line_period.get("end")
        )

        return NormalizedSponsorshipEvent(
            provider=self.code,
            event_id=event_id,
            event_type=event_type,
            action=action,
            email=email,
            user_id_hint=user_id_hint,
            external_id=external_id,
            amount_cents=amount_cents,
            currency=currency or "EUR",
            tier_slug_hint=tier_slug_hint,
            period_end=period_end,
            raw_metadata={
                "stripe_customer": str(obj.get("customer") or ""),
                "stripe_object_id": str(obj.get("id") or ""),
            },
        )


class KoFiAdapter(SponsorshipProviderAdapter):
    """Adapter for Ko-fi webhooks (supports form-encoded `data={...}` and raw JSON)."""

    code = "kofi"
    label = "Ko-fi"

    def extract_payload(self, request) -> dict[str, Any]:
        post_data = getattr(request, "POST", None)
        if post_data is not None and post_data.get("data"):
            raw_json = str(post_data.get("data"))
            try:
                parsed = _loads_strict_json(raw_json)
            except (json.JSONDecodeError, ValueError) as exc:
                raise ValueError("Ko-fi form 'data' field is not valid JSON.") from exc
            if not isinstance(parsed, dict):
                raise ValueError("Ko-fi payload must be a JSON object.")
            return parsed

        raw_body = getattr(request, "body", b"") or b""
        if not raw_body:
            raise ValueError("Empty Ko-fi webhook body.")
        body_text = raw_body.decode("utf-8", errors="strict")

        # Handle URL-encoded `data=<json>` bodies even if Content-Type wasn't parsed into request.POST
        stripped = body_text.lstrip()
        if not stripped.startswith("{"):
            qs = parse_qs(body_text, keep_blank_values=False)
            if "data" in qs and qs["data"]:
                try:
                    parsed = _loads_strict_json(qs["data"][0])
                except (json.JSONDecodeError, ValueError) as exc:
                    raise ValueError("Ko-fi form 'data' field is not valid JSON.") from exc
                if not isinstance(parsed, dict):
                    raise ValueError("Ko-fi payload must be a JSON object.")
                return parsed

        try:
            parsed = _loads_strict_json(body_text)
        except (json.JSONDecodeError, ValueError) as exc:
            raise ValueError("Ko-fi webhook body is not valid JSON.") from exc
        if not isinstance(parsed, dict):
            raise ValueError("Ko-fi payload must be a JSON object.")
        return parsed

    def verify_signature(self, request, secret: str) -> bool:
        if not secret:
            return False
        try:
            payload = self.extract_payload(request)
        except (ValueError, UnicodeDecodeError):
            return False
        token = str(payload.get("verification_token") or "")
        if not token:
            return False
        return hmac.compare_digest(secret, token)

    def parse_event(self, request, payload: dict[str, Any]) -> NormalizedSponsorshipEvent:
        del request
        raw_type = str(payload.get("type") or "").strip()
        raw_type_lower = raw_type.lower()
        is_first_sub = bool(payload.get("is_first_subscription_payment"))
        is_sub = bool(payload.get("is_subscription_payment"))

        if raw_type_lower == "donation":
            action = "activate"
        elif raw_type_lower == "subscription":
            action = "activate" if is_first_sub else "renew"
        elif raw_type_lower in ("cancellation", "subscription_cancelled", "subscription_canceled"):
            action = "cancel"
        else:
            action = "ignore"

        event_id = str(
            payload.get("message_id") or payload.get("kofi_transaction_id") or ""
        ).strip()
        external_id = str(
            payload.get("kofi_transaction_id") or payload.get("message_id") or ""
        ).strip()
        email = str(payload.get("email") or "").strip()
        amount_cents = _decimal_major_to_cents(payload.get("amount"))
        currency = (str(payload.get("currency") or "EUR").strip().upper()[:8]) or "EUR"
        tier_name = str(payload.get("tier_name") or "").strip()
        tier_slug_hint = slugify(tier_name) if tier_name else ""
        period_end = _parse_datetime(payload.get("period_end"))

        return NormalizedSponsorshipEvent(
            provider=self.code,
            event_id=event_id,
            event_type=raw_type,
            action=action,
            email=email,
            user_id_hint=str(payload.get("user_id") or "").strip(),
            external_id=external_id,
            amount_cents=amount_cents,
            currency=currency or "EUR",
            tier_slug_hint=tier_slug_hint,
            period_end=period_end,
            raw_metadata={
                "from_name": str(payload.get("from_name") or ""),
                "is_subscription_payment": is_sub,
                "tier_name": tier_name,
            },
        )


class LiberapayAdapter(SponsorshipProviderAdapter):
    """Adapter for Liberapay webhook/bridge sync payloads signed with X-Virtual-Pipe-Organ-Signature."""

    code = "liberapay"
    label = "Liberapay"

    def verify_signature(self, request, secret: str) -> bool:
        if not secret:
            return False
        sig = _get_header(
            request,
            "X-Virtual-Pipe-Organ-Signature",
            "HTTP_X_VIRTUAL_PIPE_ORGAN_SIGNATURE",
        )
        raw_body = getattr(request, "body", b"") or b""
        return _verify_hmac_sha256(raw_body, secret, sig)

    def parse_event(self, request, payload: dict[str, Any]) -> NormalizedSponsorshipEvent:
        del request
        event_id = str(payload.get("event_id") or payload.get("id") or "").strip()
        event_type = str(payload.get("event_type") or payload.get("type") or "").strip()
        explicit_action = str(payload.get("action") or "").strip().lower()

        if explicit_action in ("activate", "renew", "cancel", "expire", "ignore"):
            action = explicit_action
        else:
            et_lower = event_type.lower()
            if et_lower in ("patron.created", "donation.created", "donation.active", "activate"):
                action = "activate"
            elif et_lower in ("patron.renewed", "payment.succeeded", "donation.renewed", "renew"):
                action = "renew"
            elif et_lower in ("patron.canceled", "patron.cancelled", "donation.canceled", "cancel"):
                action = "cancel"
            elif et_lower in ("patron.expired", "donation.expired", "expire"):
                action = "expire"
            else:
                action = "ignore"

        amount_cents = _safe_int_cents(payload.get("amount_cents"))
        if amount_cents == 0 and payload.get("amount") is not None:
            amount_cents = _decimal_major_to_cents(payload.get("amount"))

        currency = (str(payload.get("currency") or "EUR").strip().upper()[:8]) or "EUR"
        tier_raw = str(payload.get("tier_slug") or payload.get("tier") or "").strip()
        tier_slug_hint = slugify(tier_raw) if tier_raw else ""

        return NormalizedSponsorshipEvent(
            provider=self.code,
            event_id=event_id,
            event_type=event_type or action,
            action=action,
            email=str(payload.get("email") or "").strip(),
            user_id_hint=str(payload.get("user_id") or payload.get("user_id_hint") or "").strip(),
            external_id=str(payload.get("external_id") or payload.get("patron_id") or "").strip(),
            amount_cents=amount_cents,
            currency=currency or "EUR",
            tier_slug_hint=tier_slug_hint,
            period_end=_parse_datetime(payload.get("period_end") or payload.get("current_period_end")),
            raw_metadata={
                "patron_username": str(payload.get("patron_username") or ""),
            },
        )


class ManualSponsorshipAdapter(SponsorshipProviderAdapter):
    """Admin-only manual / SEPA bank transfer sponsorship adapter (never accepts webhooks)."""

    code = "manual"
    label = "Manual / Bank Transfer"

    def verify_signature(self, request, secret: str) -> bool:
        del request, secret
        return False

    def parse_event(self, request, payload: dict[str, Any]) -> NormalizedSponsorshipEvent:
        del request, payload
        return NormalizedSponsorshipEvent(
            provider=self.code,
            event_id="",
            event_type="manual",
            action="ignore",
        )


PROVIDER_REGISTRY: dict[str, SponsorshipProviderAdapter] = {}


def register_provider(adapter: SponsorshipProviderAdapter) -> SponsorshipProviderAdapter:
    """Register a SponsorshipProviderAdapter instance in the global provider registry."""
    code = (adapter.code or "").strip().lower()
    if not code:
        raise ValueError("Provider adapter must define a non-empty 'code'.")
    PROVIDER_REGISTRY[code] = adapter
    return adapter


def get_provider(code: str) -> SponsorshipProviderAdapter | None:
    """Look up a registered sponsorship provider adapter by code."""
    return PROVIDER_REGISTRY.get((code or "").strip().lower())


def list_providers() -> list[SponsorshipProviderAdapter]:
    """Return all registered sponsorship provider adapters."""
    return list(PROVIDER_REGISTRY.values())


# Register built-in adapters
register_provider(OpenCollectiveAdapter())
register_provider(StripeAdapter())
register_provider(KoFiAdapter())
register_provider(LiberapayAdapter())
register_provider(ManualSponsorshipAdapter())
