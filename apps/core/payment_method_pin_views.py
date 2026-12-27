"""API endpoints for tenant Payment Methods PIN setup and verification."""

from django.contrib.auth.hashers import check_password, make_password
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
import secrets
import time
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.models import AuditLog, GlobalSystemSettings
from apps.core.payment_method_pin import (
    LOCK_SECONDS,
    MAX_FAILED_ATTEMPTS,
    UNLOCK_SECONDS,
    lock_seconds_remaining,
    payment_method_pin_is_unlocked,
    record_failed_attempt,
    is_payment_method_pin_bypass,
    unlock_payment_methods,
    validate_new_pin,
)


def _can_manage_pin(user) -> bool:
    return bool(
        getattr(user, "is_superuser", False)
        or (
            str(getattr(user, "role", "") or "").lower() in {"admin", "super_admin", "superadmin"}
            and getattr(user, "is_staff", False)
        )
    )


def _status_payload(request, unlock_token=""):
    settings = GlobalSystemSettings.get_solo()
    bypass = is_payment_method_pin_bypass(request)
    return {
        "configured": bool(settings.payment_methods_pin_hash),
        "unlocked": bypass or payment_method_pin_is_unlocked(request),
        "bypass": bypass,
        "can_setup": _can_manage_pin(request.user),
        "locked_seconds": lock_seconds_remaining(request),
        "unlock_seconds": UNLOCK_SECONDS,
        "updated_at": settings.payment_methods_pin_updated_at,
        "unlock_token": unlock_token or None,
    }


def _audit(request, action):
    AuditLog.log_action(
        user=request.user,
        action=action,
        model_name="Payment Methods PIN",
        object_id="tenant-security",
        object_repr="Payment Methods security PIN",
        changes={"security_control": "payment_methods_pin"},
        ip_address=request.META.get("REMOTE_ADDR"),
        user_agent=request.META.get("HTTP_USER_AGENT", ""),
    )


@method_decorator(never_cache, name="dispatch")
class PaymentMethodPinStatusView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response(_status_payload(request))


class PaymentMethodPinSetupView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        if not _can_manage_pin(request.user):
            return Response(
                {"detail": "Only the tenant administrator can create the Payment Methods PIN."},
                status=status.HTTP_403_FORBIDDEN,
            )
        pin = str(request.data.get("pin") or "")
        confirmation = str(request.data.get("pin_confirm") or "")
        if pin != confirmation:
            return Response({"pin_confirm": ["PINs do not match."]}, status=status.HTTP_400_BAD_REQUEST)
        try:
            pin = validate_new_pin(pin)
        except ValueError as exc:
            return Response({"pin": [str(exc)]}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            settings = GlobalSystemSettings.objects.select_for_update().get(pk=GlobalSystemSettings.get_solo().pk)
            if settings.payment_methods_pin_hash:
                return Response(
                    {"detail": "A Payment Methods PIN already exists. Use Change PIN instead."},
                    status=status.HTTP_409_CONFLICT,
                )
            settings.payment_methods_pin_hash = make_password(pin)
            settings.payment_methods_pin_updated_at = timezone.now()
            settings.save(update_fields=["payment_methods_pin_hash", "payment_methods_pin_updated_at"])

        # Saving the PIN does not unlock Payment Methods: the page must be
        # opened with the PIN like any other session. The guard on the page
        # itself verifies straight after first-time setup.
        _audit(request, "create")
        return Response(_status_payload(request), status=status.HTTP_201_CREATED)


class PaymentMethodPinVerifyView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        if is_payment_method_pin_bypass(request):
            return Response(_status_payload(request))
        remaining = lock_seconds_remaining(request)
        if remaining:
            return Response(
                {"detail": f"Too many incorrect attempts. Try again in {remaining} seconds.", "locked_seconds": remaining},
                status=status.HTTP_423_LOCKED,
            )
        settings = GlobalSystemSettings.get_solo()
        if not settings.payment_methods_pin_hash:
            return Response(
                {"detail": "Set a Payment Methods PIN before opening this page.", "setup_required": True},
                status=status.HTTP_409_CONFLICT,
            )
        pin = str(request.data.get("pin") or "").strip()
        if not check_password(pin, settings.payment_methods_pin_hash):
            attempts = record_failed_attempt(request)
            attempts_left = max(0, MAX_FAILED_ATTEMPTS - attempts)
            detail = (
                f"Incorrect PIN. {attempts_left} attempt{'s' if attempts_left != 1 else ''} remaining."
                if attempts_left
                else f"Too many incorrect attempts. Try again in {LOCK_SECONDS // 60} minutes."
            )
            return Response(
                {"detail": detail, "attempts_left": attempts_left, "locked_seconds": LOCK_SECONDS if not attempts_left else 0},
                status=status.HTTP_423_LOCKED if not attempts_left else status.HTTP_400_BAD_REQUEST,
            )
        unlock_token = unlock_payment_methods(request)
        return Response(_status_payload(request, unlock_token))


class PaymentMethodPinChangeView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        if not _can_manage_pin(request.user):
            return Response(
                {"detail": "Only the tenant administrator can change the Payment Methods PIN."},
                status=status.HTTP_403_FORBIDDEN,
            )
        settings = GlobalSystemSettings.get_solo()
        if not settings.payment_methods_pin_hash:
            return Response({"detail": "Set the PIN first."}, status=status.HTTP_409_CONFLICT)
        if not is_payment_method_pin_bypass(request):
            current_pin = str(request.data.get("current_pin") or "").strip()
            if not check_password(current_pin, settings.payment_methods_pin_hash):
                return Response({"current_pin": ["Current PIN is incorrect."]}, status=status.HTTP_400_BAD_REQUEST)
        pin = str(request.data.get("pin") or "")
        confirmation = str(request.data.get("pin_confirm") or "")
        if pin != confirmation:
            return Response({"pin_confirm": ["PINs do not match."]}, status=status.HTTP_400_BAD_REQUEST)
        try:
            pin = validate_new_pin(pin)
        except ValueError as exc:
            return Response({"pin": [str(exc)]}, status=status.HTTP_400_BAD_REQUEST)
        settings.payment_methods_pin_hash = make_password(pin)
        settings.payment_methods_pin_updated_at = timezone.now()
        settings.save(update_fields=["payment_methods_pin_hash", "payment_methods_pin_updated_at"])
        # The new hash invalidates every existing unlock, including this one.
        _audit(request, "update")
        return Response(_status_payload(request))


RESET_OTP_PURPOSE = "payment_method_pin_reset"
RESET_OTP_TTL_SECONDS = 10 * 60
RESET_OTP_COOLDOWN_SECONDS = 60
RESET_OTP_MAX_ATTEMPTS = 5


def _reset_otp_cache_key(user_id) -> str:
    return f"otp_cache_value:{RESET_OTP_PURPOSE}:{user_id}"


def _mask_email(email: str) -> str:
    if not email or "@" not in email:
        return ""
    local, domain = email.split("@", 1)
    if len(local) <= 2:
        masked = local[0] + "*" * max(0, len(local) - 1)
    else:
        masked = local[0] + "*" * (len(local) - 2) + local[-1]
    return f"{masked}@{domain}"


class PaymentMethodPinResetRequestView(APIView):
    """Send a 6-digit OTP to the tenant admin's email to reset the Payment Methods PIN."""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        if not _can_manage_pin(request.user):
            return Response(
                {"detail": "Only the tenant administrator can reset the Payment Methods PIN."},
                status=status.HTTP_403_FORBIDDEN,
            )
        email = str(getattr(request.user, "email", "") or "").strip()
        if not email:
            return Response(
                {"detail": "Your administrator account does not have an email address configured."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        settings = GlobalSystemSettings.get_solo()
        if not settings.payment_methods_pin_hash:
            return Response(
                {"detail": "No Payment Methods PIN is set yet. Create one instead."},
                status=status.HTTP_409_CONFLICT,
            )

        from apps.core.otp_service import OTPService, OTPRateLimitedError

        code = f"{secrets.randbelow(1_000_000):06d}"
        expires_at = timezone.now() + timezone.timedelta(seconds=RESET_OTP_TTL_SECONDS)
        try:
            otp = OTPService._issue_cache_otp(
                user=request.user,
                purpose=RESET_OTP_PURPOSE,
                code=code,
                expires_at=expires_at,
                cooldown_seconds=RESET_OTP_COOLDOWN_SECONDS,
            )
        except OTPRateLimitedError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_429_TOO_MANY_REQUESTS)

        try:
            OTPService.send_otp_email(user=request.user, otp=otp)
        except Exception:
            cache.delete(_reset_otp_cache_key(request.user.id))
            cache.delete(f"otp_cache_rate:{RESET_OTP_PURPOSE}:{request.user.id}")
            return Response(
                {"detail": "Could not send verification email. Please try again."},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        return Response({
            "detail": f"Verification code sent to {_mask_email(email)}.",
            "email_hint": _mask_email(email),
            "expires_in": RESET_OTP_TTL_SECONDS,
        })


class PaymentMethodPinResetConfirmView(APIView):
    """Verify the email OTP and replace the tenant Payment Methods PIN."""

    permission_classes = [IsAuthenticated]

    def post(self, request):
        if not _can_manage_pin(request.user):
            return Response(
                {"detail": "Only the tenant administrator can reset the Payment Methods PIN."},
                status=status.HTTP_403_FORBIDDEN,
            )
        otp_code = str(request.data.get("otp") or "").strip()
        if not (otp_code.isdigit() and len(otp_code) == 6):
            return Response({"otp": ["Enter the 6-digit verification code sent to your email."]}, status=status.HTTP_400_BAD_REQUEST)

        pin = str(request.data.get("pin") or "")
        confirmation = str(request.data.get("pin_confirm") or "")
        if pin != confirmation:
            return Response({"pin_confirm": ["PINs do not match."]}, status=status.HTTP_400_BAD_REQUEST)
        try:
            pin = validate_new_pin(pin)
        except ValueError as exc:
            return Response({"pin": [str(exc)]}, status=status.HTTP_400_BAD_REQUEST)

        cache_key = _reset_otp_cache_key(request.user.id)
        entry = cache.get(cache_key)
        if not entry or float(entry.get("expires_at", 0)) < time.time():
            cache.delete(cache_key)
            return Response(
                {"detail": "Verification code has expired. Request a new code."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not secrets.compare_digest(str(entry.get("code", "")), otp_code):
            failed = int(entry.get("failed_attempts", 0)) + 1
            if failed >= RESET_OTP_MAX_ATTEMPTS:
                cache.delete(cache_key)
                return Response(
                    {"detail": "Too many incorrect codes. Request a new verification code."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            entry["failed_attempts"] = failed
            remaining_ttl = max(1, int(float(entry["expires_at"]) - time.time()))
            cache.set(cache_key, entry, timeout=remaining_ttl)
            attempts_left = RESET_OTP_MAX_ATTEMPTS - failed
            return Response(
                {"detail": f"Incorrect verification code. {attempts_left} attempt{'s' if attempts_left != 1 else ''} remaining."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # OTP verified — consume it and save the new PIN
        cache.delete(cache_key)
        with transaction.atomic():
            settings = GlobalSystemSettings.objects.select_for_update().get(pk=GlobalSystemSettings.get_solo().pk)
            settings.payment_methods_pin_hash = make_password(pin)
            settings.payment_methods_pin_updated_at = timezone.now()
            settings.save(update_fields=["payment_methods_pin_hash", "payment_methods_pin_updated_at"])

        _audit(request, "update")
        unlock_token = unlock_payment_methods(request)
        return Response(_status_payload(request, unlock_token))
