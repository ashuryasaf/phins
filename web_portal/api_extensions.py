"""
PHINS API Extensions for Community Foundations and OTP Security

This module provides API handlers for:
- Community Foundation management
- OTP Security (CAPTCHA, login verification)
- Device trust management
- Foundation billing integration for customer dashboard

Integration with server.py:
  Import and call these handlers from do_GET/do_POST based on path matching.

Data Persistence:
  Foundation data is automatically persisted to disk and survives server restarts.
  Backups are created before critical operations.
  Foundation deposits are integrated with customer billing for dashboard visibility.
"""

import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Dict, Any, Optional, Tuple, List

from security.request_sanitizer import finite_float

logger = logging.getLogger("phins.api_extensions")

# Video Agents Service
try:
    from services.video_agents_service import get_video_agents_service
    VIDEO_AGENTS_AVAILABLE = True
except ImportError:
    VIDEO_AGENTS_AVAILABLE = False
    print("Warning: Video agents service not available")

# Import services
try:
    from services.foundation_service import (
        get_foundation_service,
        init_foundation_service,
        FoundationCreateRequest,
    )
    FOUNDATION_SERVICE_AVAILABLE = True
except ImportError:
    FOUNDATION_SERVICE_AVAILABLE = False
    print("Warning: Foundation service not available")

# Import billing integration
try:
    from services.foundation_billing_integration import (
        get_billing_integration,
        FoundationBillingIntegration
    )
    BILLING_INTEGRATION_AVAILABLE = True
except ImportError:
    BILLING_INTEGRATION_AVAILABLE = False
    print("Warning: Foundation billing integration not available")

# Import persistence service
try:
    from services.foundation_persistence_service import (
        get_persistence_service
    )
    PERSISTENCE_AVAILABLE = True
except ImportError:
    PERSISTENCE_AVAILABLE = False
    print("Warning: Foundation persistence not available")

# Import backup service
try:
    from services.ledger_backup_service import (
        get_backup_service
    )
    BACKUP_AVAILABLE = True
except ImportError:
    BACKUP_AVAILABLE = False
    print("Warning: Ledger backup service not available")

try:
    from services.otp_security_service import (
        get_otp_security_service,
        OTPPurpose,
    )
    OTP_SERVICE_AVAILABLE = True
except ImportError:
    OTP_SERVICE_AVAILABLE = False
    print("Warning: OTP security service not available")

# Import contribution payment service for enhanced payment processing
try:
    from services.contribution_payment_service import (
        get_payment_service,
        init_payment_service,
        ContributionPaymentService,
        PaymentMethod,
        PaymentStatus,
        MAX_UPLOAD_SIZE,
        SUPPORTED_DOCUMENT_TYPES
    )
    PAYMENT_SERVICE_AVAILABLE = True
except ImportError:
    PAYMENT_SERVICE_AVAILABLE = False
    print("Warning: Contribution payment service not available")

try:
    from services.community_messaging_service import get_community_messaging_service
    COMMUNITY_MESSAGING_AVAILABLE = True
except ImportError:
    COMMUNITY_MESSAGING_AVAILABLE = False
    print("Warning: Community messaging service not available")

try:
    from services.customer_agent.communication import get_customer_communication_agent
    CUSTOMER_COMMUNICATION_AGENT_AVAILABLE = True
except ImportError:
    CUSTOMER_COMMUNICATION_AGENT_AVAILABLE = False
    print("Warning: Customer communication agent not available")

# Shared data stores for cross-dashboard integration
_contribution_ledger: Dict = {}
_admin_dashboard_data: Dict = {}
_accounting_dashboard_data: Dict = {}
PHINS_TEST_MODE = str(os.environ.get('PHINS_TEST_MODE', '')).lower() in ('1', 'true', 'yes', 'y')
EXPOSE_DEMO_OTP = PHINS_TEST_MODE or str(os.environ.get('PHINS_EXPOSE_DEMO_OTP', '')).lower() in (
    '1', 'true', 'yes', 'y'
)
_EMAIL_PROVIDER_TYPES = {
    'smtp', 'sendgrid', 'ses', 'mailgun', 'resend', 'active_notifications', 'infobip',
}
_EMAIL_PROVIDER_ALIASES = {
    'send_grid': 'sendgrid',
    'sendgrid_api': 'sendgrid',
    'sg': 'sendgrid',
    'aws_ses': 'ses',
    'amazon_ses': 'ses',
    'amazon_simple_email_service': 'ses',
    'amazonses': 'ses',
    'sesv2': 'ses',
    'mail_gun': 'mailgun',
    'mailgun_api': 'mailgun',
    'resend_api': 'resend',
    'resendapi': 'resend',
    'active_notifications': 'active_notifications',
    'active-notifications': 'active_notifications',
    'activenotifications': 'active_notifications',
    'pingram': 'active_notifications',
    'notificationapi': 'active_notifications',
    'notification_api': 'active_notifications',
    # Infobip (shared credentials with SMS OTP delivery).
    'info_bip': 'infobip',
    'info-bip': 'infobip',
    'infobip_api': 'infobip',
    'infobip_email': 'infobip',
}
_TRUTHY_VALUES = {'1', 'true', 'yes', 'y', 'on'}
_PRODUCTION_ENV_NAMES = {'prod', 'production', 'live'}
_REGISTRATION_OTP_PURPOSES = {'registration', 'email_verification'}


def _env_or_notification_default(name: str, default: str = '') -> str:
    """
    Read config from environment first, then notification defaults if available.

    This keeps provider detection aligned with NotificationConfig.
    """
    raw_value = os.environ.get(name)
    if raw_value is not None:
        return str(raw_value or '').strip()

    try:
        from services.notification_service import NotificationConfig
        return str(getattr(NotificationConfig, name, default) or '').strip()
    except Exception:
        return str(default or '').strip()


def _normalize_provider_alias_token(raw_provider: Optional[str]) -> str:
    """Normalize provider token for robust alias handling."""
    normalized = str(raw_provider or '').strip().lower()
    if not normalized:
        return ''
    normalized = re.sub(r'[\s\-.]+', '_', normalized)
    normalized = re.sub(r'_+', '_', normalized).strip('_')
    return normalized


def _aws_identity_configured() -> bool:
    """Check whether AWS runtime credentials are available.

    Delegates to the notification service so SES fallback detection stays
    aligned with the SES/SNS send paths, which resolve credentials through
    botocore's default chain (env vars, shared config, ECS/EKS task roles,
    and EC2 instance-profile metadata). Falls back to an env-only probe if the
    service module is unavailable.
    """
    try:
        from services.notification_service import _aws_identity_configured as _svc_aws_identity_configured
        return _svc_aws_identity_configured()
    except Exception:
        return any(
            str(os.environ.get(name, '') or '').strip()
            for name in (
                'AWS_ACCESS_KEY_ID',
                'AWS_PROFILE',
                'AWS_WEB_IDENTITY_TOKEN_FILE',
                'AWS_CONTAINER_CREDENTIALS_RELATIVE_URI',
                'AWS_CONTAINER_CREDENTIALS_FULL_URI',
                'AWS_ROLE_ARN',
            )
        )


def _normalize_email_provider_type(raw_provider: Optional[str]) -> str:
    """Normalize provider aliases and default safely."""
    normalized = _normalize_provider_alias_token(raw_provider)
    if not normalized:
        return 'smtp'
    normalized = _EMAIL_PROVIDER_ALIASES.get(normalized, normalized)
    if normalized in _EMAIL_PROVIDER_TYPES:
        return normalized
    return 'smtp'


def _configured_email_provider_types() -> List[str]:
    """
    Resolve configured email providers for delivery fallback.

    Order preserves operator preference first, then auto-detected alternatives.
    """
    provider_types: List[str] = []

    configured_provider = _normalize_email_provider_type(
        _env_or_notification_default('EMAIL_PROVIDER', 'smtp')
    )
    if configured_provider in _EMAIL_PROVIDER_TYPES:
        provider_types.append(configured_provider)

    if _env_or_notification_default('SENDGRID_API_KEY'):
        provider_types.append('sendgrid')
    if (
        _env_or_notification_default('MAILGUN_API_KEY')
        and _env_or_notification_default('MAILGUN_DOMAIN')
    ):
        provider_types.append('mailgun')
    if _env_or_notification_default('RESEND_API_KEY'):
        provider_types.append('resend')
    if (
        _env_or_notification_default('ACTIVE_NOTIFICATIONS_API_KEY')
        or _env_or_notification_default('PINGRAM_API_KEY')
        or _env_or_notification_default('NOTIFICATIONAPI_API_KEY')
    ):
        provider_types.append('active_notifications')
    if (
        _env_or_notification_default('INFOBIP_API_KEY')
        and _env_or_notification_default('INFOBIP_BASE_URL')
    ):
        provider_types.append('infobip')
    if _aws_identity_configured():
        provider_types.append('ses')

    # Keep SMTP as final safety-net attempt.
    provider_types.append('smtp')

    unique: List[str] = []
    for provider in provider_types:
        if provider not in unique:
            unique.append(provider)

    return unique


def _resolve_session_email(session: Dict[str, Any]) -> str:
    """Resolve the user's email from session or customer records."""
    email = str(session.get('email') or '').strip()
    if email:
        return email

    customer_id = str(session.get('customer_id') or '').strip()
    if not customer_id:
        return ''

    try:
        from web_portal.server import CUSTOMERS, REGISTERED_CUSTOMERS
    except Exception:
        return ''

    customer = CUSTOMERS.get(customer_id) or REGISTERED_CUSTOMERS.get(customer_id) or {}
    return str(customer.get('email') or '').strip()


def _portal_module():
    """The already-loaded portal server module, whatever name it was
    imported under (``web_portal.server`` in pytest, ``server`` on the
    fallback import path, ``__main__`` when run directly). Never re-imports
    a second copy of the server."""
    import sys as _sys
    for name in ('web_portal.server', 'server', '__main__'):
        module = _sys.modules.get(name)
        if module is not None and hasattr(module, 'get_agent_job_queue'):
            return module
    from web_portal import server as module  # last resort (not yet loaded)
    return module


def _runtime_environment_name() -> str:
    """Best-effort runtime environment detector."""
    for env_key in ('PHINS_ENV', 'ENVIRONMENT', 'RAILWAY_ENVIRONMENT_NAME', 'NODE_ENV'):
        raw_value = str(os.environ.get(env_key, '') or '').strip().lower()
        if raw_value:
            return raw_value
    return 'development'


def _is_production_runtime() -> bool:
    """Authoritative production check for OTP-exposure decisions.

    ``_runtime_environment_name`` only inspects ``PHINS_ENV`` / ``ENVIRONMENT`` /
    ``RAILWAY_ENVIRONMENT_NAME`` / ``NODE_ENV``, so a deployment configured with
    the documented ``PHINS_ENVIRONMENT=production`` (the variable used by
    ``scripts/entrypoint.sh`` and ``security.secrets_policy``) was not detected
    as production here — and therefore echoed live verification codes back to
    callers. This widens detection to the shared policy, which also understands
    ``ENV``/``RAILWAY_ENVIRONMENT``/``RENDER``.

    ``PHINS_TEST_MODE`` is deliberately *not* allowed to mask an explicit
    production label: this function answers "is this a production runtime", and
    the test-harness allowance belongs to the individual exposure decisions
    (see ``_demo_otp_exposure_allowed``) so a mislabelled deployment cannot
    unlock code exposure by also setting the test flag.
    """
    if _runtime_environment_name() in _PRODUCTION_ENV_NAMES:
        return True
    try:
        from security.secrets_policy import _is_production

        environ = {k: v for k, v in os.environ.items() if k != 'PHINS_TEST_MODE'}
        if _is_production(environ):
            return True
    except Exception:
        pass
    return False


def _demo_otp_exposure_allowed() -> bool:
    """Whether a plaintext OTP may be echoed back in an API response.

    ``PHINS_EXPOSE_DEMO_OTP`` is a demo/debug aid: it returns the live
    verification code to the caller. Without a production guard, setting it on a
    production deployment (or leaving it set after a demo) hands an attacker the
    code for any account they can name — including password-reset codes — which
    is a direct account-takeover path. Test mode stays unconditionally allowed so
    the pytest harness keeps asserting on ``demo_otp_code``.
    """
    if not EXPOSE_DEMO_OTP:
        return False
    if PHINS_TEST_MODE:
        return True
    return not _is_production_runtime()


def _allow_registration_demo_otp_fallback() -> bool:
    """
    Allow OTP fallback code exposure only for non-production registration flows.

    Operators can override with PHINS_ALLOW_REGISTRATION_DEMO_OTP_FALLBACK.

    Production detection goes through ``_is_production_runtime`` rather than
    ``_runtime_environment_name`` alone: the latter never inspected
    ``PHINS_ENVIRONMENT`` (or ``RENDER``), so a deployment configured the
    documented way was treated as development and would echo live registration
    verification codes back to the caller.
    """
    explicit_override = os.environ.get('PHINS_ALLOW_REGISTRATION_DEMO_OTP_FALLBACK')
    if explicit_override is not None:
        return str(explicit_override).strip().lower() in _TRUTHY_VALUES

    return not _is_production_runtime()


def _registration_otp_fallback_eligible(purpose: Optional[str]) -> bool:
    """Restrict fallback OTP exposure to registration verification flows."""
    normalized = str(purpose or '').strip().lower()
    return normalized in _REGISTRATION_OTP_PURPOSES


def _apply_registration_demo_otp_fallback(
    response_data: Dict[str, Any],
    otp_code: Optional[str],
    purpose: Optional[str]
) -> bool:
    """
    Populate response with demo OTP fallback for non-production registration flows.

    Returns True when fallback is applied and the request can continue.
    """
    if not otp_code or _demo_otp_exposure_allowed():
        return False
    if not _registration_otp_fallback_eligible(purpose):
        return False
    if not _allow_registration_demo_otp_fallback():
        return False

    response_data['success'] = True
    response_data['delivery_mode'] = 'demo_otp_fallback'
    response_data['demo_otp_code'] = otp_code
    response_data.pop('error_code', None)
    response_data['message'] = (
        "Email delivery is currently unavailable. Use the fallback verification "
        "code shown here to continue registration."
    )
    return True


def _create_notification_service_for_provider(
    use_mock_notifications: bool,
    provider_type: Optional[str] = None
):
    """
    Build notification service for a specific provider fallback attempt.
    """
    from services.notification_service import (
        create_notification_service,
        SMTPEmailProvider,
        SendGridEmailProvider,
        AWSSESEmailProvider,
        MailgunEmailProvider,
        ResendEmailProvider,
        ActiveNotificationsEmailProvider,
        InfobipEmailProvider,
        should_use_mock_notifications,
    )

    if use_mock_notifications or not provider_type:
        return create_notification_service(use_mock=should_use_mock_notifications())

    normalized = _normalize_email_provider_type(provider_type)
    if normalized not in _EMAIL_PROVIDER_TYPES:
        return create_notification_service(use_mock=use_mock_notifications)

    if normalized == 'sendgrid':
        provider = SendGridEmailProvider()
    elif normalized == 'ses':
        provider = AWSSESEmailProvider()
    elif normalized == 'mailgun':
        provider = MailgunEmailProvider()
    elif normalized == 'resend':
        provider = ResendEmailProvider()
    elif normalized == 'active_notifications':
        provider = ActiveNotificationsEmailProvider()
    elif normalized == 'infobip':
        provider = InfobipEmailProvider()
    else:
        provider = SMTPEmailProvider()

    return create_notification_service(use_mock=False, email_provider=provider)


def _prepare_otp_client_response(
    response_data: Dict[str, Any]
) -> Tuple[Dict[str, Any], Optional[str], Dict[str, Any]]:
    """
    Remove sensitive OTP internals from API responses.

    Returns:
        (sanitized_response, otp_code, delivery_context)

    ``delivery_context`` is a dict with the keys ``email``, ``phone``, and
    ``delivery_channel`` so callers can route the OTP code to the right
    channel without re-reading the verification record.
    """
    sanitized = dict(response_data)
    otp_code: Optional[str] = None
    delivery_context: Dict[str, Any] = {
        'email': None,
        'phone': None,
        'delivery_channel': 'email',
    }

    data = sanitized.get('data')
    if isinstance(data, dict):
        safe_data = dict(data)
        otp_code = safe_data.pop('otp_code', None)
        delivery_context['email'] = safe_data.pop('email', None)
        delivery_context['phone'] = safe_data.pop('phone', None)
        delivery_context['delivery_channel'] = (
            safe_data.get('delivery_channel') or 'email'
        )
        sanitized['data'] = safe_data

        if safe_data.get('verification_id'):
            sanitized['verification_id'] = safe_data.get('verification_id')
        if safe_data.get('masked_email'):
            sanitized['masked_email'] = safe_data.get('masked_email')
        if safe_data.get('masked_phone'):
            sanitized['masked_phone'] = safe_data.get('masked_phone')
        if safe_data.get('delivery_channel'):
            sanitized['delivery_channel'] = safe_data.get('delivery_channel')
        if safe_data.get('expires_in_seconds') is not None:
            sanitized['expires_in_seconds'] = safe_data.get('expires_in_seconds')

    if otp_code and _demo_otp_exposure_allowed():
        sanitized['demo_otp_code'] = otp_code

    return sanitized, otp_code, delivery_context


def _send_otp_email(
    email: str,
    otp_code: str,
    expiry_seconds: int,
    purpose: str,
    ip_address: Optional[str] = None
) -> Tuple[bool, Optional[str]]:
    """
    Send OTP through notification service with provider-level fallback.

    This improves delivery reliability when one provider is temporarily down
    or misconfigured while alternatives are available.
    """
    try:
        from services.notification_service import (
            NotificationRequest,
            NotificationChannel,
            NotificationPriority
        )
    except Exception as exc:
        return False, f"Notification service unavailable: {exc}"

    from services.notification_service import should_use_mock_notifications

    use_mock_notifications = should_use_mock_notifications()

    attempts: List[Tuple[str, Optional[str]]] = [('auto', None)]
    if not use_mock_notifications:
        configured_fallbacks = _configured_email_provider_types()
        default_provider = _normalize_email_provider_type(
            _env_or_notification_default('EMAIL_PROVIDER', 'smtp')
        )
        non_default_fallbacks = [
            provider for provider in configured_fallbacks
            if provider != 'smtp' and provider != default_provider
        ]
        if non_default_fallbacks:
            attempts.extend((provider, provider) for provider in non_default_fallbacks)
        # Keep SMTP as a final backstop when default provider is not SMTP.
        if 'smtp' in configured_fallbacks and default_provider != 'smtp':
            attempts.append(('smtp', 'smtp'))

    attempted_labels = set()
    errors: List[str] = []

    for label, explicit_provider in attempts:
        if label in attempted_labels:
            continue
        attempted_labels.add(label)

        try:
            notification_service = _create_notification_service_for_provider(
                use_mock_notifications=use_mock_notifications,
                provider_type=explicit_provider
            )
            result = notification_service.send(NotificationRequest(
                channel=NotificationChannel.EMAIL,
                recipient=email,
                template_id='otp_email',
                template_vars={
                    'code': otp_code,
                    'expiry_minutes': max(1, int(expiry_seconds // 60))
                },
                priority=NotificationPriority.HIGH,
                ip_address=ip_address,
                metadata={'purpose': purpose}
            ))
            if bool(result.success):
                if label != 'auto':
                    print(
                        f"[OTP] Delivery succeeded via fallback provider '{label}'"
                    )
                return True, None
            errors.append(f"{label}: {result.error_message or 'Unknown send failure'}")
        except Exception as exc:
            errors.append(f"{label}: {exc}")

    return False, "; ".join(errors) if errors else "Unable to send OTP notification"


def _send_otp_sms(
    phone: str,
    otp_code: str,
    expiry_seconds: int,
    purpose: str,
    ip_address: Optional[str] = None,
    verification_id: Optional[str] = None,
) -> Tuple[bool, Optional[str]]:
    """Send OTP via Infobip 2FA PIN when configured, else the SMS provider.

    Mirrors ``_send_otp_email`` for the SMS channel. The notification
    service already raises clear failures when the SMS provider is not
    configured, so callers can surface a useful error to the user.
    """
    try:
        from services.notification_service import (
            NotificationRequest,
            NotificationChannel,
            NotificationPriority,
            should_use_mock_notifications,
            create_notification_service,
        )
    except Exception as exc:
        return False, f"Notification service unavailable: {exc}"

    if not should_use_mock_notifications():
        try:
            from services.infobip_2fa_service import infobip_2fa_enabled, send_2fa_pin
            if infobip_2fa_enabled():
                sent, pin_id, twofa_error = send_2fa_pin(phone)
                if sent and pin_id:
                    if verification_id:
                        try:
                            from services.otp_security_service import get_otp_security_service
                            get_otp_security_service().attach_external_pin(
                                verification_id, pin_id
                            )
                        except Exception as attach_exc:
                            logger.warning(
                                "Infobip 2FA PIN sent but pinId could not be stored: %s",
                                attach_exc,
                            )
                    return True, None
                if twofa_error:
                    logger.warning(
                        "Infobip 2FA PIN send failed; falling back to SMS API: %s",
                        twofa_error,
                    )
        except Exception as exc:
            logger.warning("Infobip 2FA unavailable; falling back to SMS API: %s", exc)

    expiry_minutes = max(1, int(expiry_seconds // 60))
    sms_body = (
        f"Your PHINS verification code is {otp_code}. "
        f"It expires in {expiry_minutes} minute(s)."
    )

    try:
        service = create_notification_service(
            use_mock=should_use_mock_notifications()
        )
        result = service.send(NotificationRequest(
            channel=NotificationChannel.SMS,
            recipient=phone,
            content=sms_body,
            priority=NotificationPriority.HIGH,
            ip_address=ip_address,
            metadata={'purpose': purpose, 'kind': 'otp'},
        ))
        if bool(result.success):
            return True, None
        return False, result.error_message or "Unknown SMS send failure"
    except Exception as exc:
        return False, str(exc)


def _normalize_otp_phone(phone: Optional[str]) -> Optional[str]:
    """Strip formatting while preserving an explicit leading plus."""
    raw = str(phone or "").strip()
    if not raw:
        return None
    digits = re.sub(r"\D", "", raw)
    if len(digits) < 7:
        return None
    return f"+{digits}"


def _whatsapp_provider_configured() -> Tuple[bool, str]:
    """Return whether a real WhatsApp sender is configured (fail closed)."""
    try:
        from services.secure_notification_pipeline import SecureNotificationConfig
    except Exception:
        return False, "unavailable"
    provider = (SecureNotificationConfig.WHATSAPP_PROVIDER or "twilio").strip().lower()
    if provider == "meta":
        ready = bool(
            SecureNotificationConfig.META_WHATSAPP_TOKEN
            and SecureNotificationConfig.META_WHATSAPP_PHONE_ID
        )
        return ready, "meta"
    ready = bool(
        SecureNotificationConfig.TWILIO_ACCOUNT_SID
        and SecureNotificationConfig.TWILIO_AUTH_TOKEN
        and SecureNotificationConfig.TWILIO_WHATSAPP_NUMBER
    )
    return ready, "twilio"


def _send_otp_whatsapp(
    phone: str,
    otp_code: str,
    expiry_seconds: int,
    purpose: str,
    ip_address: Optional[str] = None,
) -> Tuple[bool, Optional[str]]:
    """Send OTP via the configured WhatsApp provider.

    Fail closed in production when credentials are missing. The pipeline's
    Twilio/Meta helpers silently mock in that case, which would mark an OTP
    as delivered without ever leaving the server.
    """
    try:
        from services.notification_service import should_use_mock_notifications
        from services.secure_notification_pipeline import (
            MetaWhatsAppProvider,
            MockWhatsAppProvider,
            SecureNotificationConfig,
            TwilioWhatsAppProvider,
        )
    except Exception as exc:
        return False, f"WhatsApp service unavailable: {exc}"

    destination = _normalize_otp_phone(phone)
    if not destination:
        return False, "A valid phone number is required for WhatsApp OTP delivery."

    expiry_minutes = max(1, int(expiry_seconds // 60))
    wa_body = (
        f"Your PHINS verification code is {otp_code}. "
        f"It expires in {expiry_minutes} minute(s). Never share this code."
    )

    if should_use_mock_notifications():
        provider = MockWhatsAppProvider()
    elif (SecureNotificationConfig.WHATSAPP_PROVIDER or "twilio").strip().lower() == "meta":
        if not (
            SecureNotificationConfig.META_WHATSAPP_TOKEN
            and SecureNotificationConfig.META_WHATSAPP_PHONE_ID
        ):
            return False, "WhatsApp provider is not configured."
        provider = MetaWhatsAppProvider()
    else:
        if not (
            SecureNotificationConfig.TWILIO_ACCOUNT_SID
            and SecureNotificationConfig.TWILIO_AUTH_TOKEN
            and SecureNotificationConfig.TWILIO_WHATSAPP_NUMBER
        ):
            return False, "WhatsApp provider is not configured."
        provider = TwilioWhatsAppProvider()

    try:
        success, _message_id, error = provider.send(to=destination, message=wa_body)
        if bool(success):
            return True, None
        return False, error or "Unknown WhatsApp send failure"
    except Exception as exc:
        return False, str(exc)


def _send_otp_via_channel(
    delivery_channel: str,
    otp_code: str,
    expiry_seconds: int,
    purpose: str,
    email: Optional[str] = None,
    phone: Optional[str] = None,
    ip_address: Optional[str] = None,
    verification_id: Optional[str] = None,
) -> Tuple[bool, Optional[str]]:
    """Dispatch OTP delivery to email, SMS, WhatsApp, or both (email+SMS).

    For ``'both'`` we treat the request as successful if at least one
    channel delivers, while still surfacing the failed channel's error
    so operators can fix it. WhatsApp is a first-class channel of its
    own — it is not folded into ``'both'``.
    """
    channel = (delivery_channel or 'email').strip().lower()
    if channel not in ('email', 'sms', 'whatsapp', 'both'):
        channel = 'email'

    email_ok = sms_ok = whatsapp_ok = False
    email_error = sms_error = whatsapp_error = None

    if channel in ('email', 'both'):
        if not email:
            email_error = "Email address is required for email OTP delivery."
        else:
            email_ok, email_error = _send_otp_email(
                email=email,
                otp_code=otp_code,
                expiry_seconds=expiry_seconds,
                purpose=purpose,
                ip_address=ip_address,
            )

    if channel in ('sms', 'both'):
        if not phone:
            sms_error = "Phone number is required for SMS OTP delivery."
        else:
            sms_ok, sms_error = _send_otp_sms(
                phone=phone,
                otp_code=otp_code,
                expiry_seconds=expiry_seconds,
                purpose=purpose,
                ip_address=ip_address,
                verification_id=verification_id,
            )

    if channel == 'whatsapp':
        if not phone:
            whatsapp_error = "A phone number is required for WhatsApp OTP delivery."
        else:
            whatsapp_ok, whatsapp_error = _send_otp_whatsapp(
                phone=phone,
                otp_code=otp_code,
                expiry_seconds=expiry_seconds,
                purpose=purpose,
                ip_address=ip_address,
            )
        return whatsapp_ok, whatsapp_error

    if channel == 'email':
        return email_ok, email_error
    if channel == 'sms':
        return sms_ok, sms_error

    if email_ok or sms_ok:
        # At least one channel succeeded; report the failed channel's
        # error so the operator can still fix the broken provider.
        if email_ok and sms_ok:
            return True, None
        failed_error = sms_error if email_ok else email_error
        return True, (
            f"Verification code delivered via "
            f"{'email' if email_ok else 'sms'}; the other channel failed: "
            f"{failed_error or 'unknown error'}"
        )

    combined = "; ".join(
        f"{name}: {err}"
        for name, err in (("email", email_error), ("sms", sms_error))
        if err
    )
    return False, combined or "Unable to deliver verification code"


def _session_user_id(session: Optional[Dict[str, Any]]) -> Optional[str]:
    """Resolve canonical user identifier from session."""
    if not session:
        return None
    customer_id = session.get('customer_id')
    return customer_id or session.get('username')


# ============================================================================
# CAPTCHA & OTP SECURITY ENDPOINTS
# ============================================================================

def handle_captcha_create(client_ip: str, body_data: Dict) -> Tuple[int, Dict]:
    """POST /api/security/captcha - Create CAPTCHA challenge"""
    if not OTP_SERVICE_AVAILABLE:
        return 503, {"error": "OTP security service not available"}
    
    service = get_otp_security_service()
    action = body_data.get('action', 'login')
    
    result = service.create_captcha_challenge(
        action=action,
        ip_address=client_ip
    )
    
    return 200 if result.success else 400, result.to_dict()


def handle_captcha_verify(client_ip: str, body_data: Dict) -> Tuple[int, Dict]:
    """POST /api/security/captcha/verify - Verify CAPTCHA response"""
    if not OTP_SERVICE_AVAILABLE:
        return 503, {"error": "OTP security service not available"}
    
    service = get_otp_security_service()
    challenge_id = body_data.get('challenge_id')
    response = body_data.get('response', '')
    
    if not challenge_id:
        return 400, {"success": False, "error": "Missing challenge_id"}
    
    result = service.verify_captcha(
        challenge_id=challenge_id,
        response=response,
        ip_address=client_ip
    )
    
    return 200 if result.success else 400, result.to_dict()


def handle_otp_request(client_ip: str, body_data: Dict, user_agent: str = "") -> Tuple[int, Dict]:
    """POST /api/security/otp/request - Request OTP for verification"""
    if not OTP_SERVICE_AVAILABLE:
        return 503, {"error": "OTP security service not available"}
    
    service = get_otp_security_service()
    
    email = body_data.get('email')
    phone = (body_data.get('phone') or '').strip() or None
    delivery_channel = (body_data.get('delivery_channel') or 'email').strip().lower()
    if delivery_channel not in ('email', 'sms', 'whatsapp', 'both'):
        delivery_channel = 'email'
    purpose = body_data.get('purpose', 'login')
    user_type = body_data.get('user_type', 'customer')
    user_id = body_data.get('user_id', email)  # Use email as user_id if not provided
    device_fingerprint = body_data.get('device_fingerprint')

    # Password-reset OTPs must be requested through the dedicated
    # /api/request-password-reset route, which binds SMS delivery to the
    # account's registered phone. This generic endpoint trusts a
    # caller-supplied phone, so honouring 'password_reset' here would let an
    # attacker who knows a victim's username/email redirect the reset code to
    # their own device and take over the account.
    if str(purpose).strip().lower() == 'password_reset':
        return 400, {
            "success": False,
            "error": "Password reset codes must be requested via /api/request-password-reset.",
            "error_code": "UNSUPPORTED_PURPOSE",
        }

    # Crisis drop-all codes are minted only for the signed-in admin, on the
    # cyber desk. This generic route trusts a caller-supplied email, so it
    # must not issue that purpose.
    if str(purpose).strip().lower() == 'crisis_lockdown':
        return 400, {
            "success": False,
            "error": "Crisis lockdown codes are issued from the cyber security desk.",
            "error_code": "UNSUPPORTED_PURPOSE",
        }

    # SMS / 'both' delivery is refused here for the same reason: this generic
    # endpoint identifies the subject solely by a caller-supplied email and
    # cannot prove the caller controls the supplied phone. Honouring a
    # caller-supplied phone would let an attacker who knows a victim's email
    # have that account's OTP delivered to their own device and satisfy any
    # downstream step that trusts the verification. SMS-bound codes must go
    # through a flow that targets the account's registered phone (for example
    # /api/request-password-reset), so restrict this endpoint to email.
    if delivery_channel in ('sms', 'whatsapp', 'both'):
        return 400, {
            "success": False,
            "error": (
                "Phone-channel verification is not available on this endpoint; "
                "codes are delivered via email."
            ),
            "error_code": "UNSUPPORTED_CHANNEL",
        }

    # Email is required as the user identifier.
    if not email:
        return 400, {"success": False, "error": "Email is required"}

    # Convert purpose string to enum
    try:
        purpose_enum = OTPPurpose(purpose)
    except ValueError:
        purpose_enum = OTPPurpose.LOGIN
    
    result = service.create_otp_verification(
        user_type=user_type,
        user_id=user_id,
        email=email,
        purpose=purpose_enum,
        ip_address=client_ip,
        user_agent=user_agent,
        device_fingerprint=device_fingerprint,
        phone=phone,
        delivery_channel=delivery_channel,
    )
    
    response_data, otp_code, delivery_context = _prepare_otp_client_response(result.to_dict())

    if result.success:
        expiry_seconds = int(response_data.get('expires_in_seconds', 300) or 300)
        notification_sent = False
        notification_error = None

        if otp_code:
            notification_sent, notification_error = _send_otp_via_channel(
                delivery_channel=delivery_context.get('delivery_channel') or delivery_channel,
                otp_code=otp_code,
                expiry_seconds=expiry_seconds,
                purpose=purpose,
                email=email,
                phone=phone,
                ip_address=client_ip,
                verification_id=result.verification_id,
            )
        response_data['notification_sent'] = notification_sent

        if notification_sent and notification_error:
            # Partial delivery (e.g. one leg of a 'both' request failed): still
            # surface the error so operators and users know a channel is broken.
            response_data['notification_error'] = notification_error

        if not notification_sent:
            response_data['notification_error'] = notification_error or 'Unable to send OTP notification'
            if _apply_registration_demo_otp_fallback(
                response_data=response_data,
                otp_code=otp_code,
                purpose=purpose
            ):
                return 200, response_data
            # If OTP cannot be delivered and demo OTP is disabled, fail safely.
            if not _demo_otp_exposure_allowed():
                response_data['success'] = False
                response_data['error_code'] = 'OTP_DELIVERY_FAILED'
                response_data['message'] = (
                    "Unable to deliver verification code right now. Please try again later."
                )
                return 503, response_data

    return 200 if response_data.get('success') else 400, response_data


def handle_otp_verify(client_ip: str, body_data: Dict) -> Tuple[int, Dict]:
    """POST /api/security/otp/verify - Verify OTP code"""
    if not OTP_SERVICE_AVAILABLE:
        return 503, {"error": "OTP security service not available"}
    
    service = get_otp_security_service()
    
    verification_id = body_data.get('verification_id')
    otp_code = body_data.get('otp_code')
    trust_device = body_data.get('trust_device', False)
    
    if not verification_id or not otp_code:
        return 400, {"success": False, "error": "verification_id and otp_code required"}
    
    result = service.verify_otp(
        verification_id=verification_id,
        otp_code=otp_code,
        ip_address=client_ip,
        trust_device=trust_device
    )
    
    return 200 if result.success else 400, result.to_dict()


def handle_otp_resend(client_ip: str, body_data: Dict, user_agent: str = "") -> Tuple[int, Dict]:
    """POST /api/security/otp/resend - Resend OTP code"""
    if not OTP_SERVICE_AVAILABLE:
        return 503, {"error": "OTP security service not available"}

    verification_id = body_data.get('verification_id')
    if not verification_id:
        return 400, {
            "success": False,
            "error": "verification_id is required"
        }

    service = get_otp_security_service()
    result = service.resend_otp(
        verification_id=verification_id,
        ip_address=client_ip,
        user_agent=user_agent
    )
    response_data, otp_code, delivery_context = _prepare_otp_client_response(result.to_dict())

    if result.success:
        expiry_seconds = int(response_data.get('expires_in_seconds', 300) or 300)
        delivery_channel = delivery_context.get('delivery_channel') or 'email'
        delivery_email = delivery_context.get('email')
        delivery_phone = delivery_context.get('phone')

        if otp_code:
            sent, send_error = _send_otp_via_channel(
                delivery_channel=delivery_channel,
                otp_code=otp_code,
                expiry_seconds=expiry_seconds,
                purpose='otp_resend',
                email=delivery_email,
                phone=delivery_phone,
                ip_address=client_ip,
                verification_id=verification_id,
            )
            response_data['notification_sent'] = sent
            if sent and send_error:
                # Partial delivery (e.g. one leg of a 'both' request failed):
                # still surface the error so the broken channel is visible.
                response_data['notification_error'] = send_error
            if not sent:
                response_data['notification_error'] = send_error or 'Unable to resend OTP notification'
                resend_purpose = None
                resend_data = response_data.get('data')
                if isinstance(resend_data, dict):
                    resend_purpose = resend_data.get('purpose')
                if _apply_registration_demo_otp_fallback(
                    response_data=response_data,
                    otp_code=otp_code,
                    purpose=resend_purpose
                ):
                    return 200, response_data
                if not _demo_otp_exposure_allowed():
                    response_data['success'] = False
                    response_data['error_code'] = 'OTP_DELIVERY_FAILED'
                    response_data['message'] = (
                        "Unable to resend verification code right now. Please try again later."
                    )
                    return 503, response_data

    return 200 if response_data.get('success') else 400, response_data


def handle_login_check(client_ip: str, body_data: Dict, user_agent: str = "") -> Tuple[int, Dict]:
    """POST /api/security/login/check - Check login security requirements"""
    if not OTP_SERVICE_AVAILABLE:
        return 200, {
            "success": True,
            "requires_otp": False,
            "requires_captcha": True,
            "data": {"is_trusted_device": False}
        }
    
    service = get_otp_security_service()
    
    user_type = body_data.get('user_type', 'customer')
    user_id = body_data.get('user_id', '')
    email = body_data.get('email', '')
    device_fingerprint = body_data.get('device_fingerprint')
    
    result = service.check_login_requirements(
        user_type=user_type,
        user_id=user_id,
        email=email,
        ip_address=client_ip,
        user_agent=user_agent,
        device_fingerprint=device_fingerprint
    )
    
    return 200, result.to_dict()


def handle_security_welcome_report(session: Dict, body_data: Dict) -> Tuple[int, Dict]:
    """
    POST /api/security/communications/welcome-report
    Send a branded welcome package with diversified executive report.
    """
    if not CUSTOMER_COMMUNICATION_AGENT_AVAILABLE:
        return 503, {"error": "Customer communication agent not available"}
    if not session:
        return 401, {"error": "Authentication required"}

    caller_user_id = _session_user_id(session)
    if not caller_user_id:
        return 401, {"error": "Authentication required"}

    customer_id = body_data.get('customer_id') or caller_user_id
    if session.get('role') not in ['admin', 'underwriter', 'accountant'] and customer_id != caller_user_id:
        return 403, {"error": "You can only send your own welcome package"}

    email = str(body_data.get('email', '')).strip().lower()
    if not email:
        return 400, {"error": "email is required"}

    customer_name = body_data.get('customer_name') or body_data.get('name') or "PHINS Customer"
    policies = body_data.get('policies', [])
    bills = body_data.get('bills', [])
    accounts = body_data.get('accounts', [])
    communities = body_data.get('communities', [])
    whatsapp_phone = body_data.get('whatsapp_phone') or body_data.get('phone')

    require_otp_validation = bool(body_data.get('require_otp_validation', False))
    otp_code = body_data.get('otp_code')
    otp_identifier = body_data.get('otp_identifier')
    from services.notification_service import create_notification_service, VerificationType

    otp_type_raw = str(body_data.get('otp_verification_type', VerificationType.ACCOUNT_ACTIVATION.value))
    try:
        otp_verification_type = VerificationType(otp_type_raw)
    except ValueError:
        return 400, {"error": f"Invalid otp_verification_type: {otp_type_raw}"}

    use_mock_notifications = PHINS_TEST_MODE or str(
        os.environ.get('PHINS_USE_MOCK_NOTIFICATIONS', '')
    ).lower() in ('1', 'true', 'yes', 'y')
    notification_service = create_notification_service(use_mock=use_mock_notifications)
    agent = get_customer_communication_agent(notification_service=notification_service)

    result = agent.send_welcome_package(
        customer_id=customer_id,
        customer_name=customer_name,
        email=email,
        policies=policies,
        bills=bills,
        accounts=accounts,
        communities=communities,
        whatsapp_phone=whatsapp_phone,
        login_url=body_data.get('login_url', '/login.html'),
        require_otp_validation=require_otp_validation,
        otp_code=otp_code,
        otp_identifier=otp_identifier,
        otp_verification_type=otp_verification_type,
        actor=str(session.get('username') or caller_user_id),
    )

    return (200 if result.get('success') else 400), result


# ============================================================================
# FOUNDATION ENDPOINTS
# ============================================================================

def handle_foundations_list(session: Dict, query_params: Dict) -> Tuple[int, Dict]:
    """GET /api/foundations - List user's foundations"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    service = get_foundation_service()
    
    # Get user's foundations
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    
    foundations = service.get_user_foundations(user_id)
    
    return 200, {
        "items": foundations,
        "total": len(foundations)
    }


def handle_foundation_create(session: Dict, body_data: Dict) -> Tuple[int, Dict]:
    """POST /api/foundations - Create new foundation"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    service = get_foundation_service()
    
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    
    request = FoundationCreateRequest(
        name=body_data.get('name', ''),
        foundation_type=body_data.get('foundation_type', 'custom'),
        description=body_data.get('description', ''),
        founder_id=user_id,
        founder_type='customer' if customer_id else 'staff',
        max_members=int(body_data.get('max_members')) if body_data.get('max_members') else None
    )
    
    result = service.create_foundation(request)
    
    return 201 if result.success else 400, result.to_dict()


def handle_foundation_get(session: Dict, foundation_id: str) -> Tuple[int, Dict]:
    """GET /api/foundations/{id} - Get foundation details"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    service = get_foundation_service()
    foundation = service.get_foundation(foundation_id)
    
    if not foundation:
        return 404, {"error": "Foundation not found"}
    
    return 200, foundation


def handle_foundation_activate(session: Dict, foundation_id: str) -> Tuple[int, Dict]:
    """POST /api/foundations/{id}/activate - Activate draft foundation"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    service = get_foundation_service()
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    
    result = service.activate_foundation(foundation_id, user_id)
    
    return 200 if result.success else 400, result.to_dict()


def handle_foundation_contribute(session: Dict, foundation_id: str, body_data: Dict) -> Tuple[int, Dict]:
    """POST /api/foundations/{id}/contribute - Make contribution"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    service = get_foundation_service()
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    
    # Get first fund for the foundation
    funds = service.get_foundation_funds(foundation_id)
    if not funds:
        return 400, {"error": "No funds available for contribution"}
    
    fund_id = body_data.get('fund_id') or funds[0]['id']
    amount = finite_float(body_data.get('amount', 0))
    
    if amount <= 0:
        return 400, {"error": "Amount must be positive"}
    
    result = service.make_contribution(
        foundation_id=foundation_id,
        fund_id=fund_id,
        member_id=user_id,
        amount=amount,
        notes=body_data.get('notes', '')
    )
    
    return 200 if result.get('success') else 400, result


def handle_foundation_invite(session: Dict, foundation_id: str, body_data: Dict) -> Tuple[int, Dict]:
    """POST /api/foundations/{id}/invite - Create invitation"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    service = get_foundation_service()
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    
    result = service.create_invitation(
        foundation_id=foundation_id,
        invited_by=user_id,
        invited_email=body_data.get('email'),
        max_uses=body_data.get('max_uses', 1),
        expires_days=body_data.get('expires_days', 7)
    )
    
    return 200 if result.get('success') else 400, result


# ============================================================================
# FOUNDATION MEMBER ENDPOINTS
# ============================================================================

def handle_foundation_members_list(session: Dict, foundation_id: str, query_params: Dict) -> Tuple[int, Dict]:
    """GET /api/foundations/{id}/members - List foundation members"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    service = get_foundation_service()
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    
    # Check if user is member of this foundation
    member = service._get_member_by_user(foundation_id, user_id)
    if not member:
        return 403, {"error": "You are not a member of this foundation"}
    
    include_pending = query_params.get('include_pending', ['false'])[0].lower() == 'true'
    
    # Only founders/admins can see pending members
    if include_pending and member['role'] not in ['founder', 'admin']:
        include_pending = False
    
    members = service.get_foundation_members(foundation_id, include_pending=include_pending)
    
    return 200, {
        "items": members,
        "total": len(members),
        "foundation_id": foundation_id,
        "user_role": member['role']
    }


def handle_foundation_member_approve(session: Dict, foundation_id: str, member_id: str) -> Tuple[int, Dict]:
    """POST /api/foundations/{id}/members/{member_id}/approve - Approve pending member"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    service = get_foundation_service()
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    
    result = service.approve_member(foundation_id, member_id, user_id)
    
    if result.success:
        return 200, {"success": True, "message": "Member approved", "data": result.data}
    else:
        return 400, {"success": False, "error": result.error_message}


def handle_foundation_member_reject(session: Dict, foundation_id: str, member_id: str, body_data: Dict) -> Tuple[int, Dict]:
    """POST /api/foundations/{id}/members/{member_id}/reject - Reject pending member"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    service = get_foundation_service()
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    
    reason = body_data.get('reason', '')
    result = service.reject_member(foundation_id, member_id, user_id, reason)
    
    if result.success:
        return 200, {"success": True, "message": "Member rejected", "data": result.data}
    else:
        return 400, {"success": False, "error": result.error_message}


def handle_foundation_member_remove(session: Dict, foundation_id: str, member_id: str, body_data: Dict) -> Tuple[int, Dict]:
    """POST /api/foundations/{id}/members/{member_id}/remove - Remove active member"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    service = get_foundation_service()
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    
    reason = body_data.get('reason', '')
    result = service.remove_member(foundation_id, member_id, user_id, reason)
    
    if result.success:
        return 200, {"success": True, "message": "Member removed", "data": result.data}
    else:
        return 400, {"success": False, "error": result.error_message}


def handle_foundation_member_role(session: Dict, foundation_id: str, member_id: str, body_data: Dict) -> Tuple[int, Dict]:
    """POST /api/foundations/{id}/members/{member_id}/role - Update member role"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    service = get_foundation_service()
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    
    new_role = body_data.get('role', '')
    result = service.update_member_role(foundation_id, member_id, new_role, user_id)
    
    if result.success:
        return 200, {"success": True, "message": f"Role updated to {new_role}", "data": result.data}
    else:
        return 400, {"success": False, "error": result.error_message}


# ============================================================================
# FOUNDATION VOTING ENDPOINTS
# ============================================================================

def handle_foundation_votes_list(session: Dict, foundation_id: str, query_params: Dict) -> Tuple[int, Dict]:
    """GET /api/foundations/{id}/votes - List foundation votes"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    service = get_foundation_service()
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    
    # Check if user is member of this foundation
    member = service._get_member_by_user(foundation_id, user_id)
    if not member:
        return 403, {"error": "You are not a member of this foundation"}
    
    status = query_params.get('status', [None])[0]
    limit = int(query_params.get('limit', ['50'])[0])
    
    if status == 'active':
        votes = service.get_active_votes(foundation_id)
    else:
        votes = service.get_all_votes(foundation_id, status=status, limit=limit)
    
    # Add user's vote status to each vote
    for vote in votes:
        vote_status = service.get_member_vote_status(vote['id'], user_id)
        vote['user_vote'] = vote_status
    
    return 200, {
        "items": votes,
        "total": len(votes),
        "foundation_id": foundation_id
    }


def handle_foundation_vote_get(session: Dict, foundation_id: str, vote_id: str) -> Tuple[int, Dict]:
    """GET /api/foundations/{id}/votes/{vote_id} - Get vote details"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    service = get_foundation_service()
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    
    # Check if user is member of this foundation
    member = service._get_member_by_user(foundation_id, user_id)
    if not member:
        return 403, {"error": "You are not a member of this foundation"}
    
    vote = service.get_vote(vote_id)
    if not vote or vote['foundation_id'] != foundation_id:
        return 404, {"error": "Vote not found"}
    
    # Add user's vote status
    vote['user_vote'] = service.get_member_vote_status(vote_id, user_id)
    
    # Get vote casts if admin or founder
    if member['role'] in ['founder', 'admin']:
        vote['casts'] = service.get_vote_casts(vote_id)
    
    return 200, vote


def handle_foundation_vote_create(session: Dict, foundation_id: str, body_data: Dict) -> Tuple[int, Dict]:
    """POST /api/foundations/{id}/votes - Create a new vote"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    service = get_foundation_service()
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    
    result = service.create_vote(
        foundation_id=foundation_id,
        created_by=user_id,
        proposal_type=body_data.get('proposal_type', 'general'),
        title=body_data.get('title', ''),
        description=body_data.get('description', ''),
        threshold=finite_float(body_data.get('threshold', 0.50)),
        duration_days=int(body_data.get('duration_days', 7)),
        subject=body_data.get('subject', ''),
        summary=body_data.get('summary', ''),
        outlines=body_data.get('outlines'),
        voting_mechanism=body_data.get('voting_mechanism', 'simple_majority'),
        options=body_data.get('options')
    )
    
    return 201 if result.get('success') else 400, result


def handle_foundation_vote_cast(session: Dict, foundation_id: str, vote_id: str, body_data: Dict) -> Tuple[int, Dict]:
    """POST /api/foundations/{id}/votes/{vote_id}/cast - Cast a vote"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    service = get_foundation_service()
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    
    result = service.cast_vote(
        vote_id=vote_id,
        member_id=user_id,
        choice=body_data.get('choice', ''),
        reason=body_data.get('reason', ''),
        ranked_choices=body_data.get('ranked_choices')
    )
    
    return 200 if result.get('success') else 400, result


def handle_foundation_vote_close(session: Dict, foundation_id: str, vote_id: str) -> Tuple[int, Dict]:
    """POST /api/foundations/{id}/votes/{vote_id}/close - Close a vote early"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    service = get_foundation_service()
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    
    result = service.close_vote(vote_id, user_id)
    
    return 200 if result.get('success') else 400, result


def handle_foundation_vote_approve(session: Dict, foundation_id: str, vote_id: str) -> Tuple[int, Dict]:
    """POST /api/foundations/{id}/votes/{vote_id}/approve - Approve a pending vote proposal"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    service = get_foundation_service()
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    
    result = service.approve_vote(vote_id, user_id)
    
    return 200 if result.get('success') else 400, result


# ============================================================================
# FOUNDATION CLAIMS ENDPOINTS
# ============================================================================

def handle_foundation_claims_list(session: Dict, foundation_id: str, query_params: Dict) -> Tuple[int, Dict]:
    """GET /api/foundations/{id}/claims - List foundation claims"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    service = get_foundation_service()
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    
    # Check if user is member of this foundation
    member = service._get_member_by_user(foundation_id, user_id)
    if not member:
        return 403, {"error": "You are not a member of this foundation"}
    
    status = query_params.get('status', [None])[0]
    claims = service.get_foundation_claims(foundation_id, status=status)
    
    return 200, {
        "items": claims,
        "total": len(claims),
        "foundation_id": foundation_id
    }


def handle_foundation_claim_submit(session: Dict, foundation_id: str, body_data: Dict) -> Tuple[int, Dict]:
    """POST /api/foundations/{id}/claims - Submit a claim"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    service = get_foundation_service()
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    
    result = service.submit_claim(
        foundation_id=foundation_id,
        fund_id=body_data.get('fund_id', ''),
        claimant_id=user_id,
        claim_type=body_data.get('claim_type', 'general'),
        amount=finite_float(body_data.get('amount', 0)),
        description=body_data.get('description', ''),
        supporting_docs=body_data.get('supporting_docs')
    )
    
    return 201 if result.get('success') else 400, result


def handle_foundation_claim_approve(session: Dict, foundation_id: str, claim_id: str, body_data: Dict) -> Tuple[int, Dict]:
    """POST /api/foundations/{id}/claims/{claim_id}/approve - Approve a claim"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    service = get_foundation_service()
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    
    approved_amount = body_data.get('approved_amount')
    if approved_amount:
        approved_amount = finite_float(approved_amount)
    
    result = service.approve_claim(
        claim_id=claim_id,
        approver_id=user_id,
        approved_amount=approved_amount,
        notes=body_data.get('notes', '')
    )
    
    return 200 if result.get('success') else 400, result


# ============================================================================
# FOUNDATION BILLING & REPORTS ENDPOINTS
# ============================================================================

def handle_foundation_billing(session: Dict, foundation_id: str) -> Tuple[int, Dict]:
    """GET /api/foundations/{id}/billing - Get billing summary"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    service = get_foundation_service()
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    
    # Check if user is member of this foundation
    member = service._get_member_by_user(foundation_id, user_id)
    if not member:
        return 403, {"error": "You are not a member of this foundation"}
    
    billing = service.get_foundation_billing_summary(foundation_id)
    
    if 'error' in billing:
        return 404, billing
    
    return 200, billing


def handle_foundation_member_billing(session: Dict, foundation_id: str, member_user_id: str) -> Tuple[int, Dict]:
    """GET /api/foundations/{id}/members/{member_id}/billing - Get member billing history"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    service = get_foundation_service()
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    
    # Check if user is member of this foundation and has rights to view
    member = service._get_member_by_user(foundation_id, user_id)
    if not member:
        return 403, {"error": "You are not a member of this foundation"}
    
    # Can only view own billing unless admin/founder
    if member_user_id != user_id and member['role'] not in ['founder', 'admin']:
        return 403, {"error": "You can only view your own billing history"}
    
    billing = service.get_member_billing_history(foundation_id, member_user_id)
    
    if 'error' in billing:
        return 404, billing
    
    return 200, billing


def handle_foundation_report(session: Dict, foundation_id: str, query_params: Dict) -> Tuple[int, Dict]:
    """GET /api/foundations/{id}/report - Get foundation report"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    service = get_foundation_service()
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    
    # Check if user is member of this foundation
    member = service._get_member_by_user(foundation_id, user_id)
    if not member:
        return 403, {"error": "You are not a member of this foundation"}
    
    report_type = query_params.get('type', ['summary'])[0]
    report = service.get_foundation_report(foundation_id, report_type)
    
    if 'error' in report:
        return 404, report
    
    return 200, report


# ============================================================================
# COMPREHENSIVE NFT LEDGER ENDPOINTS
# ============================================================================

def handle_comprehensive_ledger(session: Dict, query_params: Dict) -> Tuple[int, Dict]:
    """GET /api/foundation-ledger/comprehensive - Get comprehensive NFT ledger with all transactions"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 200, {"transactions": [], "statistics": {}, "total_count": 0}
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    service = get_foundation_service()
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    
    foundation_id = query_params.get('foundation_id', [None])[0]
    limit = int(query_params.get('limit', ['100'])[0])
    
    ledger = service.get_comprehensive_ledger(
        user_id=user_id,
        foundation_id=foundation_id,
        limit=limit
    )
    
    return 200, ledger


def handle_vote_statistics(session: Dict, query_params: Dict) -> Tuple[int, Dict]:
    """GET /api/foundation-votes/statistics - Get comprehensive voting statistics"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 200, {"summary": {}, "type_breakdown": {}, "recent_votes": []}
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    service = get_foundation_service()
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    
    foundation_id = query_params.get('foundation_id', [None])[0]
    
    stats = service.get_vote_statistics(
        foundation_id=foundation_id,
        user_id=user_id if not foundation_id else None
    )
    
    return 200, stats


def handle_foundation_csv_report(session: Dict, foundation_id: str, query_params: Dict) -> Tuple[int, Dict]:
    """GET /api/foundations/{id}/export/csv - Export foundation data as CSV"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    service = get_foundation_service()
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    
    # Check if user is member of this foundation
    member = service._get_member_by_user(foundation_id, user_id)
    if not member:
        return 403, {"error": "You are not a member of this foundation"}
    
    # Only founders and admins can export data
    if member['role'] not in ['founder', 'admin']:
        return 403, {"error": "Only founders and admins can export data"}
    
    report_type = query_params.get('type', ['transactions'])[0]
    
    csv_data = service.generate_csv_report(foundation_id, report_type)
    
    foundation = service.get_foundation(foundation_id)
    filename = f"{foundation['name'].replace(' ', '_')}_{report_type}_{datetime.now(timezone.utc).strftime('%Y%m%d')}.csv"
    
    return 200, {
        "success": True,
        "data": csv_data,
        "filename": filename,
        "content_type": "text/csv"
    }


# ============================================================================
# WALLET & PAYMENT ENDPOINTS
# ============================================================================

def handle_wallet_balance(session: Dict) -> Tuple[int, Dict]:
    """GET /api/foundation-wallet/balance - Get customer wallet balance"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 200, {"wallet_balance": 0, "currency": "USD"}
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    service = get_foundation_service()
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    
    wallet = service.get_customer_wallet_balance(user_id)
    return 200, wallet


def handle_wallet_deposit(session: Dict, body_data: Dict) -> Tuple[int, Dict]:
    """POST /api/foundation-wallet/deposit - Deposit funds to wallet"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    service = get_foundation_service()
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    
    amount = finite_float(body_data.get('amount', 0))
    payment_method = body_data.get('payment_method', 'credit_card')
    payment_reference = body_data.get('payment_reference', '')
    
    if amount <= 0:
        return 400, {"error": "Amount must be positive"}
    
    result = service.deposit_to_wallet(
        customer_id=user_id,
        amount=amount,
        payment_method=payment_method,
        payment_reference=payment_reference
    )
    
    return 200 if result.get('success') else 400, result


def handle_contribution_with_billing(session: Dict, foundation_id: str, body_data: Dict) -> Tuple[int, Dict]:
    """
    POST /api/foundations/{id}/contribute-billing - Make contribution with full billing integration
    
    Enhanced version with:
    - Credit card payment processing with validation
    - Bank transfer support
    - Wallet payment support
    - Document upload support (up to 500MB)
    - AI assessment and recommendations
    - Ledger recording
    - Dashboard integration (admin, accounting)
    """
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    service = get_foundation_service()
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    
    # Get foundation info
    foundation = service.get_foundation(foundation_id)
    if not foundation:
        return 404, {"error": "Foundation not found"}
    
    # Get fund_id
    funds = service.get_foundation_funds(foundation_id)
    if not funds:
        return 400, {"error": "No funds available for contribution"}
    
    fund_id = body_data.get('fund_id') or funds[0]['id']
    fund = next((f for f in funds if f['id'] == fund_id), funds[0])
    
    amount = finite_float(body_data.get('amount', 0))
    payment_method = body_data.get('payment_method', 'wallet')
    notes = body_data.get('notes', '')
    documents = body_data.get('documents', [])  # List of document uploads
    
    if amount <= 0:
        return 400, {"error": "Amount must be positive"}
    
    # Use enhanced payment service if available
    if PAYMENT_SERVICE_AVAILABLE:
        payment_service = get_payment_service(
            ledger=_contribution_ledger,
            admin_dashboard=_admin_dashboard_data,
            accounting_dashboard=_accounting_dashboard_data
        )
        
        # Process based on payment method
        if payment_method == 'credit_card':
            # Credit card payment with validation
            card_number = body_data.get('card_number', '')
            exp_month = int(body_data.get('exp_month', 0))
            exp_year = int(body_data.get('exp_year', 0))
            cvv = body_data.get('cvv', '')
            cardholder_name = body_data.get('cardholder_name', '')
            billing_zip = body_data.get('billing_zip', '')
            
            if not all([card_number, exp_month, exp_year, cvv, cardholder_name]):
                return 400, {"error": "Missing credit card information. Required: card_number, exp_month, exp_year, cvv, cardholder_name"}
            
            result = payment_service.process_credit_card_payment(
                customer_id=user_id,
                foundation_id=foundation_id,
                foundation_name=foundation['name'],
                fund_id=fund_id,
                fund_name=fund['name'],
                amount=amount,
                card_number=card_number,
                exp_month=exp_month,
                exp_year=exp_year,
                cvv=cvv,
                cardholder_name=cardholder_name,
                billing_zip=billing_zip,
                notes=notes,
                documents=documents
            )
            
            if result.get('success'):
                # Also record to foundation service for fund balance update
                service.make_contribution_with_billing(
                    foundation_id=foundation_id,
                    fund_id=fund_id,
                    member_id=user_id,
                    amount=amount,
                    payment_method=payment_method,
                    payment_reference=result.get('transaction_id', ''),
                    notes=notes
                )
            
            return 200 if result.get('success') else 400, result
        
        elif payment_method == 'bank_transfer':
            # Bank transfer
            bank_name = body_data.get('bank_name', '')
            account_last4 = body_data.get('account_last4', '')
            routing_number = body_data.get('routing_number', '')
            
            result = payment_service.process_bank_transfer(
                customer_id=user_id,
                foundation_id=foundation_id,
                foundation_name=foundation['name'],
                fund_id=fund_id,
                fund_name=fund['name'],
                amount=amount,
                bank_name=bank_name,
                account_last4=account_last4,
                routing_number=routing_number,
                notes=notes,
                documents=documents
            )
            
            if result.get('success'):
                service.make_contribution_with_billing(
                    foundation_id=foundation_id,
                    fund_id=fund_id,
                    member_id=user_id,
                    amount=amount,
                    payment_method=payment_method,
                    payment_reference=result.get('transaction_id', ''),
                    notes=notes
                )
            
            return 200 if result.get('success') else 400, result
        
        elif payment_method == 'wallet':
            # Wallet payment
            wallet = service.get_customer_wallet_balance(user_id)
            wallet_balance = wallet.get('wallet_balance', 0)
            
            result = payment_service.process_wallet_payment(
                customer_id=user_id,
                foundation_id=foundation_id,
                foundation_name=foundation['name'],
                fund_id=fund_id,
                fund_name=fund['name'],
                amount=amount,
                wallet_balance=wallet_balance,
                notes=notes,
                documents=documents
            )
            
            if result.get('success'):
                service.make_contribution_with_billing(
                    foundation_id=foundation_id,
                    fund_id=fund_id,
                    member_id=user_id,
                    amount=amount,
                    payment_method=payment_method,
                    payment_reference=result.get('transaction_id', ''),
                    notes=notes
                )
            
            return 200 if result.get('success') else 400, result
    
    # Fallback to original implementation if payment service not available
    payment_reference = body_data.get('payment_reference', '')
    wallet_id = body_data.get('wallet_id', '')
    
    # If using wallet, verify sufficient balance
    if payment_method == 'wallet':
        wallet = service.get_customer_wallet_balance(user_id)
        if wallet['wallet_balance'] < amount:
            return 400, {
                "error": "Insufficient wallet balance",
                "wallet_balance": wallet['wallet_balance'],
                "required_amount": amount
            }
    
    result = service.make_contribution_with_billing(
        foundation_id=foundation_id,
        fund_id=fund_id,
        member_id=user_id,
        amount=amount,
        payment_method=payment_method,
        payment_reference=payment_reference,
        wallet_id=wallet_id,
        notes=notes
    )
    
    return 200 if result.get('success') else 400, result


def handle_contribution_document_upload(session: Dict, body_data: Dict) -> Tuple[int, Dict]:
    """
    POST /api/contribution-documents/upload - Upload document for a contribution
    
    Supports large file uploads up to 500MB including videos, PDFs, images, etc.
    """
    if not PAYMENT_SERVICE_AVAILABLE:
        return 503, {"error": "Document upload service not available"}
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    
    transaction_id = body_data.get('transaction_id', '')
    file_name = body_data.get('file_name', '')
    file_data = body_data.get('file_data', '')  # Base64 encoded
    file_type = body_data.get('file_type', '')
    description = body_data.get('description', '')
    
    if not all([transaction_id, file_name, file_data, file_type]):
        return 400, {"error": "Missing required fields: transaction_id, file_name, file_data, file_type"}
    
    # Validate file type
    if file_type not in SUPPORTED_DOCUMENT_TYPES:
        return 400, {
            "error": f"Unsupported file type: {file_type}",
            "supported_types": SUPPORTED_DOCUMENT_TYPES
        }
    
    # Validate file size (base64 is ~33% larger than binary)
    estimated_size = len(file_data) * 3 // 4
    if estimated_size > MAX_UPLOAD_SIZE:
        return 400, {
            "error": f"File too large. Maximum size is {MAX_UPLOAD_SIZE / (1024*1024):.0f}MB",
            "estimated_size_mb": estimated_size / (1024*1024)
        }

    # Security scan uploaded file content
    try:
        from security.file_scanner import scan_base64_payload
        scan_result = scan_base64_payload(
            file_data,
            filename=file_name,
            declared_content_type=file_type,
        )
        if not scan_result.safe:
            try:
                from security.intrusion_detector import record_upload_threat
                record_upload_threat("api_extension", file_name, scan_result.threats)
            except Exception:
                pass
            return 400, {
                "error": "File rejected by security scan",
                "details": scan_result.threat_summary,
            }
    except ImportError:
        pass

    payment_service = get_payment_service(
        ledger=_contribution_ledger,
        admin_dashboard=_admin_dashboard_data,
        accounting_dashboard=_accounting_dashboard_data
    )
    
    result = payment_service.upload_document_for_contribution(
        transaction_id=transaction_id,
        file_name=file_name,
        file_data_base64=file_data,
        file_type=file_type,
        uploaded_by=user_id,
        description=description
    )
    
    return 200 if result.get('success') else 400, result


def handle_contribution_ai_assessment(session: Dict, query_params: Dict) -> Tuple[int, Dict]:
    """
    GET /api/contribution-assessment - Get AI assessment for contributions
    
    Returns AI-powered insights, recommendations, and summaries for the user's contributions.
    """
    if not PAYMENT_SERVICE_AVAILABLE:
        return 200, {
            "available": False,
            "message": "AI assessment service not available"
        }
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    
    payment_service = get_payment_service(
        ledger=_contribution_ledger,
        admin_dashboard=_admin_dashboard_data,
        accounting_dashboard=_accounting_dashboard_data
    )
    
    # Get user's recent transactions
    transactions = payment_service.get_customer_transactions(user_id, limit=20)
    
    if not transactions:
        return 200, {
            "available": True,
            "customer_id": user_id,
            "message": "No contribution history found",
            "recommendations": [
                {
                    "type": "getting_started",
                    "title": "Welcome to Foundation Contributions",
                    "content": "Make your first contribution to join the community safety net. Start small and build up over time."
                }
            ]
        }
    
    # Aggregate assessment data
    total_contributed = sum(tx.get('amount', 0) for tx in transactions)
    avg_contribution = total_contributed / len(transactions)
    
    # Get the most recent AI assessment
    latest_assessment = None
    for tx in transactions:
        if tx.get('ai_assessment'):
            latest_assessment = tx['ai_assessment']
            break
    
    return 200, {
        "available": True,
        "customer_id": user_id,
        "summary": {
            "total_contributions": len(transactions),
            "total_amount": total_contributed,
            "average_amount": round(avg_contribution, 2),
            "last_contribution": transactions[0].get('created_at') if transactions else None
        },
        "latest_assessment": latest_assessment,
        "recommendations": latest_assessment.get('recommendations', []) if latest_assessment else [],
        "advice": latest_assessment.get('advice', []) if latest_assessment else []
    }


def handle_admin_contribution_dashboard(session: Dict) -> Tuple[int, Dict]:
    """
    GET /api/admin/contribution-dashboard - Get admin contribution dashboard data
    
    Returns aggregated contribution data for admin monitoring.
    """
    if not session or session.get('role') != 'admin':
        return 403, {"error": "Admin access required"}
    
    dashboard_data = {
        "contributions": _admin_dashboard_data.get('contributions', {
            'total_amount': 0,
            'total_count': 0,
            'by_method': {},
            'recent': []
        }),
        "ledger_stats": {
            "total_entries": len(_contribution_ledger),
            "verified_entries": sum(1 for e in _contribution_ledger.values() if e.get('verified'))
        },
        "last_updated": _admin_dashboard_data.get('last_updated', datetime.now(timezone.utc).isoformat())
    }
    
    return 200, dashboard_data


def handle_accounting_contribution_dashboard(session: Dict) -> Tuple[int, Dict]:
    """
    GET /api/accounting/contribution-dashboard - Get accounting contribution dashboard data
    
    Returns financial data for accounting/reporting purposes.
    """
    if not session:
        return 401, {"error": "Authentication required"}
    
    role = session.get('role', '')
    if role not in ['admin', 'accountant', 'actuary']:
        return 403, {"error": "Access denied. Required role: admin, accountant, or actuary"}
    
    accounting_data = {
        "transactions": _accounting_dashboard_data.get('transactions', {
            'total_revenue': 0,
            'total_fees': 0,
            'net_revenue': 0,
            'by_foundation': {},
            'recent': []
        }),
        "summary": {
            "total_processed": _accounting_dashboard_data.get('transactions', {}).get('total_revenue', 0),
            "total_fees_collected": _accounting_dashboard_data.get('transactions', {}).get('total_fees', 0),
            "net_to_foundations": _accounting_dashboard_data.get('transactions', {}).get('net_revenue', 0)
        },
        "last_updated": _accounting_dashboard_data.get('last_updated', datetime.now(timezone.utc).isoformat())
    }
    
    return 200, accounting_data


def handle_contribution_ledger(session: Dict, query_params: Dict) -> Tuple[int, Dict]:
    """
    GET /api/contribution-ledger - Get contribution ledger entries
    
    Returns verified ledger entries for contributions with cryptographic hashes.
    """
    if not session:
        return 401, {"error": "Authentication required"}
    
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    is_admin = session.get('role') == 'admin'
    
    # Filter by customer if not admin
    if is_admin:
        entries = list(_contribution_ledger.values())
    else:
        entries = [e for e in _contribution_ledger.values() if e.get('customer_id') == user_id]
    
    # Sort by timestamp
    entries.sort(key=lambda x: x.get('timestamp', ''), reverse=True)
    
    # Apply limit
    limit = int(query_params.get('limit', ['50'])[0])
    entries = entries[:limit]
    
    return 200, {
        "items": entries,
        "total": len(entries),
        "verified_count": sum(1 for e in entries if e.get('verified'))
    }


def handle_foundation_activities(session: Dict, foundation_id: str, query_params: Dict) -> Tuple[int, Dict]:
    """GET /api/foundations/{id}/activities - Get foundation activities"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    service = get_foundation_service()
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    
    # Check if user is member of this foundation
    member = service._get_member_by_user(foundation_id, user_id)
    if not member:
        return 403, {"error": "You are not a member of this foundation"}
    
    limit = int(query_params.get('limit', ['50'])[0])
    activities = service.get_foundation_activities(foundation_id, limit=limit)
    
    return 200, {
        "items": activities,
        "total": len(activities),
        "foundation_id": foundation_id
    }


def handle_foundation_messages_list(session: Dict, foundation_id: str, query_params: Dict) -> Tuple[int, Dict]:
    """GET /api/foundations/{id}/messages - List community message threads."""
    if not COMMUNITY_MESSAGING_AVAILABLE:
        return 503, {"error": "Community messaging service not available"}
    if not session:
        return 401, {"error": "Authentication required"}

    user_id = _session_user_id(session)
    if not user_id:
        return 401, {"error": "Authentication required"}

    status = query_params.get('status', [''])[0] or None
    limit = int(query_params.get('limit', ['50'])[0] or 50)

    service = get_community_messaging_service()
    result = service.list_threads(
        foundation_id=foundation_id,
        user_id=user_id,
        limit=limit,
        status=status,
    )
    return (200 if result.get('success') else 400), result


def handle_foundation_message_get(
    session: Dict,
    foundation_id: str,
    thread_id: str,
    query_params: Dict
) -> Tuple[int, Dict]:
    """GET /api/foundations/{id}/messages/{thread_id} - Get thread details/messages."""
    if not COMMUNITY_MESSAGING_AVAILABLE:
        return 503, {"error": "Community messaging service not available"}
    if not session:
        return 401, {"error": "Authentication required"}

    user_id = _session_user_id(session)
    if not user_id:
        return 401, {"error": "Authentication required"}

    limit_messages = int(query_params.get('limit_messages', ['200'])[0] or 200)
    service = get_community_messaging_service()
    result = service.get_thread(
        foundation_id=foundation_id,
        user_id=user_id,
        thread_id=thread_id,
        limit_messages=limit_messages,
    )
    return (200 if result.get('success') else 400), result


def handle_foundation_message_create(session: Dict, foundation_id: str, body_data: Dict) -> Tuple[int, Dict]:
    """POST /api/foundations/{id}/messages - Create a new community message thread."""
    if not COMMUNITY_MESSAGING_AVAILABLE:
        return 503, {"error": "Community messaging service not available"}
    if not session:
        return 401, {"error": "Authentication required"}

    user_id = _session_user_id(session)
    if not user_id:
        return 401, {"error": "Authentication required"}

    service = get_community_messaging_service()
    result = service.create_thread(
        foundation_id=foundation_id,
        sender_user_id=user_id,
        title=body_data.get('title', ''),
        message=body_data.get('message', ''),
        tags=body_data.get('tags', []),
        notify_members=bool(body_data.get('notify_members', True)),
    )
    return (200 if result.get('success') else 400), result


def handle_foundation_message_reply(
    session: Dict,
    foundation_id: str,
    thread_id: str,
    body_data: Dict
) -> Tuple[int, Dict]:
    """POST /api/foundations/{id}/messages/{thread_id}/reply - Reply to a thread."""
    if not COMMUNITY_MESSAGING_AVAILABLE:
        return 503, {"error": "Community messaging service not available"}
    if not session:
        return 401, {"error": "Authentication required"}

    user_id = _session_user_id(session)
    if not user_id:
        return 401, {"error": "Authentication required"}

    service = get_community_messaging_service()
    result = service.post_reply(
        foundation_id=foundation_id,
        thread_id=thread_id,
        sender_user_id=user_id,
        content=body_data.get('message', ''),
        notify_members=bool(body_data.get('notify_members', True)),
    )
    return (200 if result.get('success') else 400), result


def handle_foundation_message_close(session: Dict, foundation_id: str, thread_id: str) -> Tuple[int, Dict]:
    """POST /api/foundations/{id}/messages/{thread_id}/close - Close thread."""
    if not COMMUNITY_MESSAGING_AVAILABLE:
        return 503, {"error": "Community messaging service not available"}
    if not session:
        return 401, {"error": "Authentication required"}

    user_id = _session_user_id(session)
    if not user_id:
        return 401, {"error": "Authentication required"}

    service = get_community_messaging_service()
    result = service.close_thread(
        foundation_id=foundation_id,
        thread_id=thread_id,
        actor_user_id=user_id,
    )
    return (200 if result.get('success') else 400), result


def handle_foundation_ledger(session: Dict, query_params: Dict) -> Tuple[int, Dict]:
    """GET /api/foundation-ledger - Get user's foundation ledger entries (activities)"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 200, {"items": [], "total": 0}
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    service = get_foundation_service()
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    
    # Get all foundations user is a member of
    foundations = service.get_user_foundations(user_id)
    
    all_activities = []
    for foundation in foundations:
        activities = service.get_foundation_activities(foundation['id'], limit=20)
        for activity in activities:
            activity['foundation_name'] = foundation['name']
        all_activities.extend(activities)
    
    # Sort by timestamp, most recent first
    all_activities.sort(key=lambda x: x.get('timestamp', ''), reverse=True)
    
    # Limit to 50 most recent
    limit = int(query_params.get('limit', ['50'])[0])
    all_activities = all_activities[:limit]
    
    return 200, {
        "items": all_activities,
        "total": len(all_activities)
    }


def handle_foundation_billing_dashboard(session: Dict, query_params: Dict) -> Tuple[int, Dict]:
    """
    GET /api/foundation-billing-dashboard - Get foundation billing data for customer dashboard
    
    This endpoint returns billing data that should appear on the customer's main dashboard,
    showing their foundation deposits, contributions, and payouts.
    """
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 200, {
            "customer_id": "",
            "foundation_billing": {
                "summary": {
                    "total_contributed": 0,
                    "total_received": 0,
                    "net_position": 0,
                    "active_foundations": 0
                },
                "recent_transactions": [],
                "transaction_count": 0
            }
        }
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    service = get_foundation_service()
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    
    # Get billing dashboard data
    dashboard_data = service.get_billing_dashboard_data(user_id)
    
    return 200, dashboard_data


def handle_foundation_create_backup(session: Dict) -> Tuple[int, Dict]:
    """POST /api/foundations/backup - Create a manual backup of foundation data (admin only)"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session or session.get('role') != 'admin':
        return 403, {"error": "Admin access required"}
    
    service = get_foundation_service()
    backup_id = service.create_backup(label="manual_backup")
    
    if backup_id:
        return 200, {"success": True, "backup_id": backup_id, "message": "Backup created successfully"}
    else:
        return 500, {"success": False, "error": "Backup creation failed"}


def handle_foundation_persistence_status(session: Dict) -> Tuple[int, Dict]:
    """GET /api/foundations/persistence-status - Get persistence service status (admin only)"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session or session.get('role') != 'admin':
        return 403, {"error": "Admin access required"}
    
    service = get_foundation_service()
    
    status = {
        "persistence_enabled": service._persistence_enabled,
        "backup_enabled": service._backup_enabled,
        "billing_integration_enabled": service._billing_enabled,
        "foundations_count": len(service._foundations),
        "members_count": len(service._members),
        "contributions_count": len(service._contributions),
        "timestamp": datetime.now(timezone.utc).isoformat()
    }
    
    # Add backup list if available
    if BACKUP_AVAILABLE:
        try:
            backup_service = get_backup_service()
            status["recent_backups"] = backup_service.list_backups(backup_type="foundation", limit=5)
        except Exception as e:
            status["backup_list_error"] = str(e)
    
    return 200, status


def handle_foundation_activity_log(session: Dict, query_params: Dict) -> Tuple[int, Dict]:
    """GET /api/foundation-activity - Get user's foundation activity log"""
    return handle_foundation_ledger(session, query_params)


def handle_foundation_join(session: Dict, body_data: Dict) -> Tuple[int, Dict]:
    """POST /api/foundations/join - Join foundation via invitation code"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    service = get_foundation_service()
    customer_id = session.get('customer_id')
    user_id = customer_id or session.get('username')
    
    code = body_data.get('code', '')
    display_name = body_data.get('display_name')
    
    result = service.join_foundation(
        code=code,
        member_id=user_id,
        member_type='customer' if customer_id else 'staff',
        display_name=display_name
    )
    
    return 200 if result.success else 400, result.to_dict()


def handle_foundation_invitations_list(session: Dict) -> Tuple[int, Dict]:
    """GET /api/foundation-invitations - List pending invitations for user"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session:
        return 401, {"error": "Authentication required"}
    
    service = get_foundation_service()
    
    email = _resolve_session_email(session)
    invitations = service.get_pending_invitations(email) if email else []
    
    return 200, {
        "items": invitations,
        "total": len(invitations)
    }


def handle_invitation_validate(code: str) -> Tuple[int, Dict]:
    """
    GET /api/foundation-invitations/validate?code=XXX - Validate invitation code
    GET /api/foundation-invitations/validate/{code} - Validate invitation code (path param)
    
    Returns foundation details if code is valid, for the frontend to display preview.
    """
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 200, {"valid": False, "error": "Foundation service is temporarily unavailable. Please try again later."}
    
    if not code or len(code) < 4:
        return 200, {"valid": False, "error": "Invalid invitation code format. Please enter a valid code."}
    
    service = get_foundation_service()
    result = service.validate_invitation(code)
    
    # If valid, enhance the response with full foundation details for frontend preview
    if result.get("valid") and result.get("foundation_id"):
        foundation = service.get_foundation(result["foundation_id"])
        if foundation:
            # Get foundation settings/rules for display
            settings = foundation.get('settings', {})
            rules = {
                "contribution_frequency": settings.get('contribution_rules', {}).get('frequency', 'monthly'),
                "min_contribution": settings.get('contribution_rules', {}).get('min_amount', 50),
                "vote_threshold": int(settings.get('voting_rules', {}).get('majority_threshold', 0.5) * 100),
                "waiting_period": settings.get('claim_rules', {}).get('waiting_period_days', 30),
                "auto_approve_threshold": settings.get('claim_rules', {}).get('auto_approve_threshold', 500)
            }
            
            result["foundation"] = {
                "id": foundation.get("id"),
                "name": foundation.get("name"),
                "foundation_type": foundation.get("foundation_type"),
                "description": foundation.get("description", ""),
                "status": foundation.get("status"),
                "current_members": foundation.get("current_members", 0),
                "max_members": foundation.get("max_members", 0),
                "is_unlimited": foundation.get("is_unlimited", False),
                "total_fund_balance": foundation.get("total_fund_balance", 0),
                "rules": rules,
                "created_at": foundation.get("created_at")
            }
            # Add invited role from invitation if available
            result["invited_role"] = "member"  # Default role for invitees
        else:
            # Foundation exists in invitation but not in storage (e.g., server restarted)
            return 200, {
                "valid": False,
                "error": "The foundation associated with this invitation no longer exists. Please request a new invitation."
            }
    
    return 200, result


# ============================================================================
# ADMIN FOUNDATION ENDPOINTS
# ============================================================================

def handle_admin_foundations_list(session: Dict, query_params: Dict) -> Tuple[int, Dict]:
    """GET /api/admin/foundations - List all foundations (admin only)"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session or session.get('role') != 'admin':
        return 403, {"error": "Admin access required"}
    
    service = get_foundation_service()
    
    status = query_params.get('status', [None])[0]
    foundations = service.list_foundations(status=status, limit=100)
    
    return 200, {
        "items": foundations,
        "total": len(foundations)
    }


def handle_admin_foundations_stats(session: Dict) -> Tuple[int, Dict]:
    """GET /api/admin/foundations/stats - Get foundation statistics (admin only)"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 200, {
            "total_foundations": 0,
            "total_members": 0,
            "total_funds": 0,
            "fund_ledger_balance": 0,
            "member_contributions": 0,
            "fund_balance_mismatches": 0,
            "fund_books_tied": True,
            "active_votes": 0
        }
    
    if not session or session.get('role') != 'admin':
        return 403, {"error": "Admin access required"}
    
    service = get_foundation_service()
    foundations = service.list_foundations(limit=1000)
    
    total_members = sum(f.get('current_members', 0) for f in foundations)
    total_funds = sum(float(f.get('total_fund_balance') or 0) for f in foundations)
    fund_ledger_balance = 0.0
    member_contributions = 0.0
    fund_balance_mismatches = 0
    for foundation in foundations:
        foundation_id = foundation.get('id')
        recorded = round(float(foundation.get('total_fund_balance') or 0), 2)
        funds = service.get_foundation_funds(foundation_id) if foundation_id else []
        fund_sum = round(sum(float(fund.get('balance') or 0) for fund in funds), 2)
        fund_ledger_balance += fund_sum
        # Lifetime giving counts members who have since left: their money stays
        # in the fund rows and in the recorded balance.
        members = (
            service.get_foundation_members(foundation_id, include_inactive=True)
            if foundation_id else []
        )
        member_contributions += sum(float(member.get('total_contributed') or 0) for member in members)
        # A recorded balance with no fund rows, or a sum that disagrees, is a
        # book gap. Empty foundations (both zero) are tied. Contributions are
        # reported separately: claim payouts reduce the fund without reducing
        # lifetime contributions.
        if funds or recorded:
            if abs(fund_sum - recorded) > 0.01:
                fund_balance_mismatches += 1
    
    return 200, {
        "total_foundations": len(foundations),
        "total_members": total_members,
        "total_funds": round(total_funds, 2),
        "fund_ledger_balance": round(fund_ledger_balance, 2),
        "member_contributions": round(member_contributions, 2),
        "fund_balance_mismatches": fund_balance_mismatches,
        "fund_books_tied": fund_balance_mismatches == 0,
        "active_votes": 0  # Would need to aggregate from votes
    }


def handle_admin_foundation_get(session: Dict, foundation_id: str) -> Tuple[int, Dict]:
    """GET /api/admin/foundations/{id} - Get foundation details (admin only)"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session or session.get('role') != 'admin':
        return 403, {"error": "Admin access required"}
    
    service = get_foundation_service()
    foundation = service.get_foundation(foundation_id)
    
    if not foundation:
        return 404, {"error": "Foundation not found"}
    
    return 200, foundation


def handle_admin_foundation_activity(
    session: Dict,
    query_params: Optional[Dict[str, List[str]]] = None
) -> Tuple[int, Dict]:
    """GET /api/admin/foundations/activity - Get recent activity (admin only)."""
    # Legacy alias for admin all-activities endpoint; keep default cap for callers
    # that do not provide explicit query params.
    effective_query_params = query_params or {'limit': ['50']}
    return handle_admin_all_activities(session, effective_query_params)


def handle_admin_foundation_suspend(session: Dict, foundation_id: str) -> Tuple[int, Dict]:
    """POST /api/admin/foundations/{id}/suspend - Suspend foundation (admin only)"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session or session.get('role') != 'admin':
        return 403, {"error": "Admin access required"}
    
    service = get_foundation_service()
    foundation = service.get_foundation(foundation_id)
    
    if not foundation:
        return 404, {"error": "Foundation not found"}
    
    # Use pipeline processing for suspend
    admin_id = session.get('username', 'admin')
    result = service.process_pipeline(foundation_id, admin_id, 'suspended', 'Suspended by admin')
    
    if result.success:
        return 200, {"success": True, "message": "Foundation suspended", "data": result.data}
    else:
        return 400, {"success": False, "error": result.error_message}


def handle_admin_foundation_reject(session: Dict, foundation_id: str, body_data: Dict) -> Tuple[int, Dict]:
    """POST /api/admin/foundations/{id}/reject - Reject foundation (admin only)"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session or session.get('role') != 'admin':
        return 403, {"error": "Admin access required"}
    
    service = get_foundation_service()
    admin_id = session.get('username', 'admin')
    reason = body_data.get('reason', '')
    
    result = service.reject_foundation(foundation_id, admin_id, reason)
    
    if result.success:
        return 200, {"success": True, "message": "Foundation rejected", "data": result.data}
    else:
        return 400, {"success": False, "error": result.error_message}


def handle_admin_foundation_activate(session: Dict, foundation_id: str) -> Tuple[int, Dict]:
    """POST /api/admin/foundations/{id}/activate - Activate foundation (admin only)"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session or session.get('role') != 'admin':
        return 403, {"error": "Admin access required"}
    
    service = get_foundation_service()
    admin_id = session.get('username', 'admin')
    
    result = service.activate_foundation(foundation_id, admin_id, is_admin=True)
    
    if result.success:
        return 200, {"success": True, "message": "Foundation activated", "data": result.data}
    else:
        return 400, {"success": False, "error": result.error_message}


def handle_admin_foundation_process_pipeline(session: Dict, foundation_id: str, body_data: Dict) -> Tuple[int, Dict]:
    """POST /api/admin/foundations/{id}/process-pipeline - Process foundation through pipeline (admin only)"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session or session.get('role') != 'admin':
        return 403, {"error": "Admin access required"}
    
    service = get_foundation_service()
    admin_id = session.get('username', 'admin')
    target_stage = body_data.get('target_stage', '')
    notes = body_data.get('notes', '')
    
    if not target_stage:
        return 400, {"error": "target_stage is required"}
    
    result = service.process_pipeline(foundation_id, admin_id, target_stage, notes)
    
    if result.success:
        return 200, {"success": True, "message": f"Foundation processed to {target_stage}", "data": result.data}
    else:
        return 400, {"success": False, "error": result.error_message}


def handle_admin_foundation_members(session: Dict, foundation_id: str) -> Tuple[int, Dict]:
    """GET /api/admin/foundations/{id}/members - Get foundation members (admin only)"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session or session.get('role') != 'admin':
        return 403, {"error": "Admin access required"}
    
    service = get_foundation_service()
    foundation = service.get_foundation(foundation_id)
    
    if not foundation:
        return 404, {"error": "Foundation not found"}
    
    members = service.get_foundation_members(foundation_id, include_pending=True)
    
    return 200, {
        "items": members,
        "total": len(members),
        "foundation_id": foundation_id,
        "foundation_name": foundation.get('name')
    }


def handle_admin_foundation_member_update(session: Dict, foundation_id: str, member_id: str, body_data: Dict) -> Tuple[int, Dict]:
    """PUT /api/admin/foundations/{foundation_id}/members/{member_id} - Update member details (admin only)"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session or session.get('role') != 'admin':
        return 403, {"error": "Admin access required"}
    
    service = get_foundation_service()
    admin_id = session.get('username', 'admin')
    
    result = service.update_member_details(
        foundation_id=foundation_id,
        member_record_id=member_id,
        actor_id=admin_id,
        display_name=body_data.get('display_name'),
        email=body_data.get('email'),
        phone=body_data.get('phone'),
        photo_url=body_data.get('photo_url')
    )
    
    if result.success:
        return 200, {"success": True, "message": "Member updated", "data": result.data}
    else:
        return 400, {"success": False, "error": result.error_message}


def handle_admin_foundation_member_photo(session: Dict, foundation_id: str, member_id: str, body_data: Dict) -> Tuple[int, Dict]:
    """POST /api/admin/foundations/{foundation_id}/members/{member_id}/photo - Update member photo (admin only)"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session or session.get('role') != 'admin':
        return 403, {"error": "Admin access required"}
    
    service = get_foundation_service()
    admin_id = session.get('username', 'admin')
    photo_url = body_data.get('photo_url', '')
    
    if not photo_url:
        return 400, {"error": "photo_url is required"}
    
    result = service.update_member_photo(
        foundation_id=foundation_id,
        member_record_id=member_id,
        photo_url=photo_url,
        actor_id=admin_id
    )
    
    if result.success:
        return 200, {"success": True, "message": "Member photo updated", "data": result.data}
    else:
        return 400, {"success": False, "error": result.error_message}


def handle_admin_foundation_activities(session: Dict, foundation_id: str) -> Tuple[int, Dict]:
    """GET /api/admin/foundations/{id}/activities - Get foundation activities (admin only)"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 503, {"error": "Foundation service not available"}
    
    if not session or session.get('role') != 'admin':
        return 403, {"error": "Admin access required"}
    
    service = get_foundation_service()
    foundation = service.get_foundation(foundation_id)
    
    if not foundation:
        return 404, {"error": "Foundation not found"}
    
    activities = service.get_foundation_activities(foundation_id, limit=100)
    
    # Add foundation name to each activity
    for activity in activities:
        activity['foundation_name'] = foundation.get('name')
    
    return 200, {
        "items": activities,
        "total": len(activities),
        "foundation_id": foundation_id,
        "foundation_name": foundation.get('name')
    }


def handle_admin_all_activities(session: Dict, query_params: Dict) -> Tuple[int, Dict]:
    """GET /api/admin/foundations/all-activities - Get all recent activities (admin only)"""
    if not FOUNDATION_SERVICE_AVAILABLE:
        return 200, {"items": [], "total": 0}
    
    if not session or session.get('role') != 'admin':
        return 403, {"error": "Admin access required"}
    
    service = get_foundation_service()
    foundations = service.list_foundations(limit=1000)
    
    all_activities = []
    for foundation in foundations:
        activities = service.get_foundation_activities(foundation['id'], limit=20)
        for activity in activities:
            activity['foundation_name'] = foundation.get('name')
        all_activities.extend(activities)
    
    # Sort by timestamp, most recent first
    all_activities.sort(key=lambda x: x.get('timestamp', ''), reverse=True)
    
    # Limit to 50 most recent
    limit = int(query_params.get('limit', ['50'])[0])
    all_activities = all_activities[:limit]
    
    return 200, {
        "items": all_activities,
        "total": len(all_activities)
    }


# ============================================================================
# AI AGENT HEALTH (admin operations surface)
# ============================================================================

def handle_ai_agents_health(session: Optional[Dict], query_params: Optional[Dict] = None) -> Tuple[int, Dict]:
    """GET /api/admin/ai-agents/health

    One read-only view of every registered software agent: descriptor,
    health probe, in-process metrics snapshot, SLO breaches, and any agent
    module that failed to import. Admin only; probes never mutate state.
    """
    if not session:
        return 401, {"error": "Authentication required"}
    if str(session.get('role') or '').strip().lower() != 'admin':
        return 403, {"error": "Admin access required"}
    try:
        from services import ai_capabilities, agent_runtime, agent_metrics
        load_failures = ai_capabilities.ensure_agents_loaded()
        agents = agent_runtime.overview()
        breaches = agent_metrics.check_slo()
        status_counts: Dict[str, int] = {}
        for agent in agents:
            key = str(agent.get('health', {}).get('status') or 'unknown')
            status_counts[key] = status_counts.get(key, 0) + 1
        try:
            from services.external_call_gateway import get_gateway
            gateway = get_gateway().snapshot()
        except Exception as exc:  # noqa: BLE001 - gateway view is additive
            gateway = {'error': str(exc)}
        return 200, {
            'agents': agents,
            'agent_count': len(agents),
            'health_summary': status_counts,
            'slo_breaches': breaches,
            'load_failures': load_failures,
            'gateway': gateway,
            'generated_at': datetime.now(timezone.utc).isoformat(),
        }
    except Exception as exc:  # noqa: BLE001 - operations view must degrade, not 500-loop
        logger.warning("ai agents health view failed: %s", exc)
        return 500, {"error": "Agent health unavailable"}


# ============================================================================
# AI AGENT EVALUATION + THRESHOLD PROMOTION (A6)
# ============================================================================

AI_AGENTS_EVAL_PREFIX = '/api/admin/ai-agents/eval/'
AI_AGENTS_PROMOTE_PATH = '/api/admin/ai-agents/thresholds/promote'
_EVAL_ROLES = {'admin', 'actuary'}


def _query_scalar(query_params: Optional[Dict], key: str) -> Optional[str]:
    value = (query_params or {}).get(key)
    if isinstance(value, (list, tuple)):
        return str(value[0]) if value else None
    return None if value is None else str(value)


def handle_ai_agent_eval(agent_id: str, session: Optional[Dict],
                         query_params: Optional[Dict] = None) -> Tuple[int, Dict]:
    """GET /api/admin/ai-agents/eval/{agent_id}

    Read-only replay of the agent's logged decisions against the human
    outcomes that followed, per segment, plus a recommend-only threshold
    proposal. Admin or actuary. Never mutates configuration.
    Query: ``min_samples`` (int), ``target_precision`` (0-1],
    ``implicit`` (``false`` to count only explicit human overrides).
    """
    if not session:
        return 401, {"error": "Authentication required"}
    if str(session.get('role') or '').strip().lower() not in _EVAL_ROLES:
        return 403, {"error": "Admin or Actuary role required"}
    from services import agent_eval
    agent_id = str(agent_id or '').strip()
    if agent_id not in agent_eval.EVALUATORS:
        return 404, {"error": f"No evaluator for agent {agent_id!r}",
                     "available": sorted(agent_eval.EVALUATORS)}
    kwargs: Dict[str, Any] = {}
    try:
        min_samples = _query_scalar(query_params, 'min_samples')
        target = _query_scalar(query_params, 'target_precision')
        implicit = _query_scalar(query_params, 'implicit')
        if agent_id == 'claims_bot':
            if min_samples is not None:
                kwargs['min_labelled'] = int(min_samples)
        else:
            if min_samples is not None:
                kwargs['min_samples'] = int(min_samples)
            if target is not None:
                kwargs['target_precision'] = finite_float(target)
            if implicit is not None:
                kwargs['include_implicit'] = str(implicit).strip().lower() not in ('0', 'false', 'no')
        if kwargs.get('min_samples', 1) < 1 or kwargs.get('min_labelled', 1) < 1:
            raise ValueError('min_samples must be >= 1')
    except (TypeError, ValueError) as exc:
        return 400, {"error": f"Invalid query parameter: {exc}"}
    try:
        report = agent_eval.evaluate(agent_id, **kwargs)
    except ValueError as exc:
        return 400, {"error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - evaluation is a view; degrade, never 500-loop
        logger.warning("agent eval failed for %s: %s", agent_id, exc)
        return 500, {"error": "Agent evaluation unavailable"}
    return 200, {"success": True, "evaluation": report}


def handle_ai_agent_threshold_promote(session: Optional[Dict], body: Optional[Dict]) -> Tuple[int, Dict]:
    """POST /api/admin/ai-agents/thresholds/promote

    Body: ``{"segment": "...", "approve": 0.9, "reject": 0.1, "reason": "..."}``.
    Admin only. Applies ``ThresholdConfig.promote`` and records the change
    twice, before/after: a durable ``audit_logs`` row and an append-only
    ``ai_decision_log`` record (``decision_type='threshold_promotion'``), so
    the calibration loop's one mutating step is as traceable as the
    decisions it changes. Fails closed: if the audit record cannot be
    written, the promotion is rolled back.
    """
    if not session:
        return 401, {"error": "Authentication required"}
    if str(session.get('role') or '').strip().lower() != 'admin':
        return 403, {"error": "Admin access required"}
    body = body if isinstance(body, dict) else {}
    segment = str(body.get('segment') or '').strip()
    if not segment:
        return 400, {"error": "segment is required"}
    try:
        approve = finite_float(body.get('approve'))
        reject = finite_float(body.get('reject'))
    except (TypeError, ValueError):
        return 400, {"error": "approve and reject must be numbers"}
    if not (0.0 <= approve <= 1.0 and 0.0 <= reject <= 1.0):
        return 400, {"error": "approve and reject must be within [0, 1]"}
    if reject >= approve:
        return 400, {"error": "reject threshold must be below approve threshold"}
    reason = str(body.get('reason') or '').strip()
    if not reason:
        return 400, {"error": "reason is required (recorded in the audit trail)"}

    from services.ai_threshold_config import get_threshold_config
    config = get_threshold_config()
    before = config.export()
    before_segment = dict(before['segments'].get(segment) or
                          {'approve': before['default_approve'], 'reject': before['default_reject'],
                           'source': 'default'})
    try:
        config.promote(segment, approve, reject)
    except ValueError as exc:
        return 400, {"error": str(exc)}
    after = config.export()
    after_segment = dict(after['segments'][segment])
    username = str(session.get('username') or 'admin')
    details = {
        'segment': segment,
        'before': before_segment,
        'after': after_segment,
        'reason': reason,
        'promoted_by': username,
        'promoted_at': datetime.now(timezone.utc).isoformat(),
    }

    decision_id = ''
    try:
        from services.ai_decision_log import get_ai_decision_log
        decision_id = get_ai_decision_log().record(
            decision_type='threshold_promotion',
            inputs={'segment': segment, 'before': before_segment, 'reason': reason},
            output={'decision': 'promoted', 'after': after_segment},
            entity_type='threshold_segment',
            entity_id=segment,
            model_version='rules-v1',
            segment=segment,
        )
    except Exception as exc:  # noqa: BLE001 - handled by the fail-closed check below
        logger.warning("threshold promotion decision-log record failed: %s", exc)
    if not decision_id:
        config.import_(before)
        return 503, {"error": "Promotion rolled back: audit record could not be written"}
    details['decision_id'] = decision_id

    audit_id = None
    try:
        portal_audit = _portal_audit_service()
        if portal_audit is not None:
            event = portal_audit.log(username, 'ai_threshold_promoted', 'threshold_segment', segment, details)
            audit_id = (event or {}).get('id')
        else:
            from services.ai_audit_bridge import record_ai_audit
            if record_ai_audit(action='ai_threshold_promoted', entity_type='threshold_segment',
                               entity_id=segment, details=details, username=username):
                audit_id = 'audit_logs'
    except Exception as exc:  # noqa: BLE001 - the decision-log record above is the fail-closed gate
        logger.warning("threshold promotion audit row failed (non-fatal): %s", exc)

    return 200, {
        "success": True,
        "segment": segment,
        "before": before_segment,
        "after": after_segment,
        "decision_id": decision_id,
        "audit_id": audit_id,
        "config": after,
    }


def _portal_audit_service():
    """The portal's ``AuditService`` when the server module is loaded (either
    import spelling), else ``None`` so the caller falls back to the bridge."""
    import sys
    for name in ('web_portal.server', 'server'):
        module = sys.modules.get(name)
        if module is not None and getattr(module, 'audit', None) is not None:
            return module.audit
    return None


# ============================================================================
# VIDEO AGENTS ENDPOINTS
# ============================================================================

def _require_admin_or_media(session: Optional[Dict]) -> Optional[Tuple[int, Dict]]:
    """Return a 401/403 error tuple if the session lacks admin or media role, else None."""
    if not session:
        return 401, {"error": "Authentication required"}
    role = str(session.get("role") or "").strip().lower()
    if role not in {"admin", "media"}:
        return 403, {"error": "Admin or Media role required for video agent operations"}
    return None


def handle_video_providers(session: Optional[Dict]) -> Tuple[int, Dict]:
    """POST /api/admin/media/video-providers — Return provider capabilities."""
    auth_error = _require_admin_or_media(session)
    if auth_error:
        return auth_error

    if not VIDEO_AGENTS_AVAILABLE:
        return 503, {"error": "Video agents service not available"}

    try:
        svc = get_video_agents_service()
        capabilities = svc.get_provider_capabilities()
        return 200, {"capabilities": capabilities}
    except Exception as exc:
        return 500, {"error": f"Failed to retrieve provider capabilities: {exc}"}


def handle_video_jobs_list(session: Optional[Dict], query_params: Dict) -> Tuple[int, Dict]:
    """GET /api/admin/media/video-jobs — List video generation jobs."""
    auth_error = _require_admin_or_media(session)
    if auth_error:
        return auth_error

    if not VIDEO_AGENTS_AVAILABLE:
        return 503, {"error": "Video agents service not available"}

    try:
        campaign_id = str(query_params.get("campaign_id", [""])[0] or "").strip()
        status_filter = str(query_params.get("status", [""])[0] or "").strip()
        limit = int(query_params.get("limit", ["100"])[0] or 100)
        svc = get_video_agents_service()
        result = svc.list_jobs(
            campaign_id=campaign_id,
            status_filter=status_filter,
            limit=max(1, min(limit, 500)),
        )
        return 200, result
    except Exception as exc:
        return 500, {"error": f"Failed to list video jobs: {exc}"}


def handle_video_agents_jobs_list(session: Optional[Dict], query_params: Dict) -> Tuple[int, Dict]:
    """GET /api/admin/media/video-agents/jobs — List video generation jobs (canonical path)."""
    return handle_video_jobs_list(session, query_params)


def handle_video_job_get(session: Optional[Dict], job_id: str) -> Tuple[int, Dict]:
    """GET /api/admin/media/video-agents/jobs/{job_id} — Poll job status."""
    auth_error = _require_admin_or_media(session)
    if auth_error:
        return auth_error

    if not VIDEO_AGENTS_AVAILABLE:
        return 503, {"error": "Video agents service not available"}

    if not job_id:
        return 400, {"error": "job_id is required"}

    try:
        svc = get_video_agents_service()
        job = svc.poll_job(job_id)
        if job is None:
            return 404, {"error": f"Job {job_id!r} not found"}
        return 200, {"job": job}
    except Exception as exc:
        return 500, {"error": f"Failed to retrieve job: {exc}"}


def handle_video_job_download(session: Optional[Dict], job_id: str) -> Tuple[int, Dict]:
    """GET /api/admin/media/video-agents/jobs/{job_id}/download — Download completed video."""
    auth_error = _require_admin_or_media(session)
    if auth_error:
        return auth_error

    if not VIDEO_AGENTS_AVAILABLE:
        return 503, {"error": "Video agents service not available"}

    if not job_id:
        return 400, {"error": "job_id is required"}

    try:
        svc = get_video_agents_service()
        result = svc.download_job_video(job_id)
        return 200, result
    except ValueError as exc:
        return 404, {"error": str(exc)}
    except Exception as exc:
        return 500, {"error": f"Download failed: {exc}"}


def handle_video_jobs_submit(session: Optional[Dict], body_data: Dict) -> Tuple[int, Dict]:
    """POST /api/admin/media/video-agents/submit — Submit a single video generation job."""
    auth_error = _require_admin_or_media(session)
    if auth_error:
        return auth_error

    if not VIDEO_AGENTS_AVAILABLE:
        return 503, {"error": "Video agents service not available"}

    campaign_id = str(body_data.get("campaign_id") or "").strip()
    provider = str(body_data.get("provider") or "gemini").strip().lower()
    pipeline_type = str(body_data.get("pipeline_type") or "introductions").strip().lower()
    submitted_by = str(
        (session or {}).get("username") or (session or {}).get("customer_id") or "admin"
    ).strip()

    try:
        params = dict(
            campaign_id=campaign_id,
            provider=provider,
            pipeline_type=pipeline_type,
            title=str(body_data.get("title") or "").strip(),
            prompt_override=str(body_data.get("prompt_override") or "").strip(),
            provider_model=str(body_data.get("provider_model") or "").strip(),
            aspect_ratio=str(body_data.get("aspect_ratio") or "16:9").strip(),
            duration_seconds=int(body_data.get("duration_seconds") or 8),
            resolution=str(body_data.get("resolution") or "720p").strip(),
            image_data_url=str(body_data.get("image_data_url") or "").strip(),
            reference_image_asset_id=str(body_data.get("reference_image_asset_id") or "").strip(),
            poll_mode=str(body_data.get("poll_mode") or "").strip(),
            auto_publish_to_hero=bool(body_data.get("auto_publish_to_hero")),
            callback_url=str(body_data.get("callback_url") or "").strip(),
            submitted_by=submitted_by,
            metadata=body_data.get("metadata") if isinstance(body_data.get("metadata"), dict) else {},
            force=bool(body_data.get("force") or body_data.get("force_regenerate")),
        )

        # A3: under PHINS_AGENT_ASYNC the provider round-trip leaves the
        # request thread; the client polls poll_url for the video job dict.
        from services.agent_job_queue import agent_async_enabled
        if agent_async_enabled():
            from services.jobs import queued_response, video_job
            from services.video_agents_service import SUPPORTED_PIPELINE_TYPES
            # Cheap, side-effect-free validation stays inline so a bad request
            # is a 400 rather than a queued job that fails; the daily caps are
            # evaluated by the handler at execution time like the service does.
            if pipeline_type not in SUPPORTED_PIPELINE_TYPES:
                return 400, {"error": (f"Unsupported pipeline type: {pipeline_type!r}. "
                                       f"Supported: {sorted(SUPPORTED_PIPELINE_TYPES)}")}
            queued = video_job.enqueue_submit(
                _portal_module().get_agent_job_queue(), params=params, submitted_by=submitted_by,
                idempotency_key=(str(body_data.get("idempotency_key") or "").strip() or None),
            )
            return 202, queued_response(queued)

        svc = get_video_agents_service()
        job = svc.submit_video_job(**params)
        if job.get("deduplicated"):
            return 200, {"job": job, "success": True, "deduplicated": True}
        return 201, {"job": job, "success": True}
    except ValueError as exc:
        return 400, {"error": str(exc)}
    except RuntimeError as exc:
        return 429, {"error": str(exc)}
    except Exception as exc:
        return 500, {"error": f"Job submission failed: {exc}"}


def handle_video_jobs_batch(session: Optional[Dict], body_data: Dict) -> Tuple[int, Dict]:
    """POST /api/admin/media/video-jobs/batch — Submit a batch of pipeline videos."""
    auth_error = _require_admin_or_media(session)
    if auth_error:
        return auth_error

    if not VIDEO_AGENTS_AVAILABLE:
        return 503, {"error": "Video agents service not available"}

    campaign_id = str(body_data.get("campaign_id") or "").strip()
    if not campaign_id:
        return 400, {"error": "campaign_id is required"}

    provider = str(body_data.get("provider") or "gemini").strip().lower()
    submitted_by = str(
        (session or {}).get("username") or (session or {}).get("customer_id") or "admin"
    ).strip()

    try:
        svc = get_video_agents_service()
        result = svc.submit_batch(
            campaign_id=campaign_id,
            provider=provider,
            pipeline_type=str(body_data.get("pipeline_type") or "").strip().lower(),
            prompt_override=str(body_data.get("prompt_override") or "").strip(),
            provider_model=str(body_data.get("provider_model") or "").strip(),
            image_data_url=str(body_data.get("image_data_url") or "").strip(),
            reference_image_asset_id=str(body_data.get("reference_image_asset_id") or "").strip(),
            poll_mode=str(body_data.get("poll_mode") or "").strip(),
            auto_publish_to_hero=bool(body_data.get("auto_publish_to_hero")),
            submitted_by=submitted_by,
            metadata=body_data.get("metadata") if isinstance(body_data.get("metadata"), dict) else {},
            callback_url=str(body_data.get("callback_url") or "").strip(),
            force=bool(body_data.get("force") or body_data.get("force_regenerate")),
        )
        return 200, result
    except ValueError as exc:
        return 400, {"error": str(exc)}
    except RuntimeError as exc:
        return 429, {"error": str(exc)}
    except Exception as exc:
        return 500, {"error": f"Batch submission failed: {exc}"}


def handle_video_jobs_retry(session: Optional[Dict], body_data: Dict) -> Tuple[int, Dict]:
    """POST /api/admin/media/video-jobs/retry — Retry a failed job."""
    auth_error = _require_admin_or_media(session)
    if auth_error:
        return auth_error

    if not VIDEO_AGENTS_AVAILABLE:
        return 503, {"error": "Video agents service not available"}

    job_id = str(body_data.get("job_id") or "").strip()
    if not job_id:
        return 400, {"error": "job_id is required"}

    retried_by = str(
        (session or {}).get("username") or (session or {}).get("customer_id") or "admin"
    ).strip()

    try:
        svc = get_video_agents_service()
        job = svc.retry_job(job_id, retried_by=retried_by)
        if job is None:
            return 404, {"error": f"Job {job_id!r} not found"}
        return 200, {"job": job, "success": True}
    except Exception as exc:
        return 500, {"error": f"Retry failed: {exc}"}


def handle_video_jobs_cancel(session: Optional[Dict], body_data: Dict) -> Tuple[int, Dict]:
    """POST /api/admin/media/video-jobs/cancel — Cancel a queued or processing job."""
    auth_error = _require_admin_or_media(session)
    if auth_error:
        return auth_error

    if not VIDEO_AGENTS_AVAILABLE:
        return 503, {"error": "Video agents service not available"}

    job_id = str(body_data.get("job_id") or "").strip()
    if not job_id:
        return 400, {"error": "job_id is required"}

    cancelled_by = str(
        (session or {}).get("username") or (session or {}).get("customer_id") or "admin"
    ).strip()

    try:
        svc = get_video_agents_service()
        job = svc.cancel_job(job_id, cancelled_by=cancelled_by)
        if job is None:
            return 404, {"error": f"Job {job_id!r} not found"}
        return 200, {"job": job, "success": True}
    except Exception as exc:
        return 500, {"error": f"Cancel failed: {exc}"}


def handle_video_webhook(session: Optional[Dict], job_id: str, body_data: Dict) -> Tuple[int, Dict]:
    """POST /api/admin/media/video-agents/jobs/{job_id}/webhook — Receive provider webhook."""
    # Webhooks may arrive without a session (provider-to-server callback)
    # We accept them but log the source
    if not VIDEO_AGENTS_AVAILABLE:
        return 503, {"error": "Video agents service not available"}

    if not job_id:
        return 400, {"error": "job_id is required"}

    try:
        svc = get_video_agents_service()
        job = svc.handle_webhook(job_id, body_data)
        if job is None:
            return 404, {"error": f"Job {job_id!r} not found"}
        return 200, {"job": job, "success": True}
    except Exception as exc:
        return 500, {"error": f"Webhook processing failed: {exc}"}


# ============================================================================
# STORYBOARD EDITOR
# ============================================================================

_STORYBOARD_PREFIX = "/api/admin/media/storyboards"


def _storyboard_tail(path: str) -> Optional[List[str]]:
    if path == _STORYBOARD_PREFIX:
        return []
    prefix = _STORYBOARD_PREFIX + "/"
    if not path.startswith(prefix):
        return None
    return [part for part in path[len(prefix):].split("/") if part]


def _storyboard_error(exc: Exception) -> Tuple[int, Dict]:
    from services.storyboard_editor import StoryboardError
    if isinstance(exc, StoryboardError):
        body = {"error": exc.message}
        body.update(exc.extra)
        return exc.status, body
    logger.exception("storyboard request failed")
    return 500, {"error": "Storyboard request failed."}


def _storyboard_actor(session: Optional[Dict]) -> str:
    return str(
        (session or {}).get("username") or (session or {}).get("customer_id") or "admin"
    ).strip()


def _seal_storyboard_reference(body: Dict) -> Dict:
    """Seal a reference from a library asset or an inline image.

    Library bytes are read locally and checked against the asset checksum.
    Remote URLs are not fetched.
    """
    from services.storyboard_editor import (
        MAX_INLINE_IMAGE_BYTES,
        StoryboardIntegrityError,
        StoryboardValidationError,
        seal_reference,
    )

    asset_id = str(body.get("asset_id") or "").strip()
    data_url = str(body.get("data_url") or "").strip()
    claimed = str(body.get("sha256") or "").strip().lower()
    label = str(body.get("label") or "").strip()
    if asset_id:
        portal = _portal_module()
        asset = (getattr(portal, "MEDIA_ASSETS", {}) or {}).get(asset_id)
        if not isinstance(asset, dict):
            raise StoryboardValidationError(f"Media asset {asset_id!r} was not found.")
        if str(asset.get("type") or "").strip().lower() != "image":
            raise StoryboardValidationError("Storyboard references must be images.")
        library_url = str(asset.get("data") or "").strip()
        raw = b""
        mime = ""
        if library_url.startswith("data:"):
            if len(library_url) > MAX_INLINE_IMAGE_BYTES * 2:
                raise StoryboardValidationError("Reference image exceeds 2 MiB.")
            raw, mime = portal.decode_media_data_url(library_url)
        else:
            file_path = str(asset.get("file_path") or "").strip()
            within = getattr(portal, "_media_path_within_storage", None)
            if (
                file_path
                and os.path.isfile(file_path)
                and callable(within)
                and within(file_path)
                and os.path.getsize(file_path) <= MAX_INLINE_IMAGE_BYTES
            ):
                with open(file_path, "rb") as handle:
                    raw = handle.read()
                mime = str(asset.get("format") or "image/png").split(";", 1)[0].strip()
            else:
                raise StoryboardValidationError(
                    "That library image has no sealed bytes in the media library."
                )
        actual = portal.compute_media_checksum(raw)
        expected = str(asset.get("checksum") or "").strip().lower()
        if expected and expected != actual:
            raise StoryboardIntegrityError(
                "Media library checksum does not match the image bytes.",
                expected_sha256=expected,
                actual_sha256=actual,
            )
        if claimed and claimed != actual:
            raise StoryboardIntegrityError(
                "Reference checksum does not match the library image.",
                expected_sha256=claimed,
                actual_sha256=actual,
            )
        if not label:
            label = str(asset.get("name") or asset_id)
        return seal_reference(
            raw=raw, mime=mime, asset_id=asset_id, label=label, expected_sha256=actual,
        )
    if not data_url:
        raise StoryboardValidationError("A reference image is required.")
    return seal_reference(data_url=data_url, label=label, expected_sha256=claimed)


def _prepare_storyboard_scenes(items: Any) -> List[Dict]:
    from services.storyboard_editor import StoryboardValidationError

    if not isinstance(items, list):
        raise StoryboardValidationError("scenes must be a list.")
    prepared: List[Dict] = []
    for item in items:
        if not isinstance(item, dict):
            raise StoryboardValidationError("Each scene must be an object.")
        scene = {
            "script": item.get("script") or "",
            "duration_seconds": item.get("duration_seconds", 8),
            "reference_mode": item.get("reference_mode") or "chain",
        }
        chosen = item.get("chosen_reference")
        if isinstance(chosen, dict) and (chosen.get("asset_id") or chosen.get("data_url")):
            scene["chosen_reference"] = _seal_storyboard_reference(chosen)
        if "end_reference" in item:
            end_reference = item.get("end_reference")
            if isinstance(end_reference, dict) and (end_reference.get("asset_id") or end_reference.get("data_url")):
                scene["end_reference"] = _seal_storyboard_reference(end_reference)
            else:
                scene["end_reference"] = {}
        prepared.append(scene)
    return prepared


def _storyboard_view(board: Dict, *, include_media: bool) -> Dict:
    from services.storyboard_editor import public_view
    return public_view(board, include_media=include_media)


def _replicate_for_storyboard() -> Tuple[bool, str]:
    """Compatibility gate used by tests. Live renders use the growth-agent check."""
    if not VIDEO_AGENTS_AVAILABLE:
        return False, ""
    caps = get_video_agents_service().get_provider_capabilities()
    replicate = (caps.get("providers") or {}).get("replicate") or {}
    model = str(replicate.get("model") or "").strip()
    models = replicate.get("models") or []
    if not model and models:
        model = str(models[0] or "").strip()
    return bool(replicate.get("enabled")), model


def _storyboard_provider_catalog() -> Dict[str, Any]:
    """The same provider list the growth agent uses. Replicate stays the default name."""
    portal = _portal_module()
    try:
        catalog = portal.media_video_provider_capabilities()
    except Exception:
        catalog = {"providers": {}, "default_provider": "replicate"}
    if not isinstance(catalog, dict):
        catalog = {"providers": {}, "default_provider": "replicate"}
    catalog = dict(catalog)
    catalog["default_provider"] = "replicate"
    slots = []
    placement = getattr(portal, "MEDIA_PLACEMENT_SLOTS", {}) or {}
    labels = {
        "hero_video_id": "Landing page",
        "login_hero_video_id": "Login landing",
        "solutions_hero_video_id": "Solutions page",
        "apply_chat_disclaimer_video_id": "Apply disclaimer",
        "apply_disclosure_video_id": "Apply disclosure",
        "claims_chat_disclaimer_video_id": "Claims disclaimer",
    }
    for key, kind in placement.items():
        if kind != "video":
            continue
        label = labels.get(key)
        if label is None and key.startswith("solutions_theater_") and key.endswith("_id"):
            label = "Solution: " + key[len("solutions_theater_"):-3].replace("_", " ")
        if label:
            slots.append({"id": key, "label": label})
    catalog["share_slots"] = slots
    return catalog


def handle_storyboard_list(session: Optional[Dict]) -> Tuple[int, Dict]:
    """GET /api/admin/media/storyboards — list storyboards and the purpose catalog."""
    auth_error = _require_admin_or_media(session)
    if auth_error:
        return auth_error
    try:
        from services.storyboard_editor import (
            DEFAULT_SCENE_SECONDS,
            VEO_DURATIONS,
            get_storyboard_editor,
            purpose_catalog,
        )
        editor = get_storyboard_editor()
        items = [
            _storyboard_view(board, include_media=False)
            for board in editor.list_boards()
        ]
        return 200, {
            "items": items,
            "total": len(items),
            "default_scene_seconds": DEFAULT_SCENE_SECONDS,
            "veo_durations": list(VEO_DURATIONS),
            "purposes": purpose_catalog(),
            "provider": "replicate",
            "providers": _storyboard_provider_catalog(),
        }
    except Exception as exc:
        return _storyboard_error(exc)


def handle_storyboard_get(session: Optional[Dict], storyboard_id: str) -> Tuple[int, Dict]:
    auth_error = _require_admin_or_media(session)
    if auth_error:
        return auth_error
    try:
        from services.storyboard_editor import get_storyboard_editor
        board = get_storyboard_editor().get(storyboard_id)
        return 200, {"storyboard": _storyboard_view(board, include_media=True)}
    except Exception as exc:
        return _storyboard_error(exc)


def handle_storyboard_slide(session: Optional[Dict], storyboard_id: str) -> Tuple[int, Dict]:
    auth_error = _require_admin_or_media(session)
    if auth_error:
        return auth_error
    try:
        from services.storyboard_editor import build_slide, get_storyboard_editor
        board = get_storyboard_editor().get(storyboard_id)
        slide = build_slide(board)
        stored = (board.get("integrity") or {}).get("slide_sha256")
        slide["stored_slide_sha256"] = stored
        slide["matches_document"] = stored == slide.get("slide_sha256")
        return 200, {"storyboard_id": storyboard_id, "slide": slide}
    except Exception as exc:
        return _storyboard_error(exc)


def handle_storyboard_verify(session: Optional[Dict], storyboard_id: str) -> Tuple[int, Dict]:
    auth_error = _require_admin_or_media(session)
    if auth_error:
        return auth_error
    try:
        from services.storyboard_editor import get_storyboard_editor
        return 200, get_storyboard_editor().verify(storyboard_id)
    except Exception as exc:
        return _storyboard_error(exc)


def _storyboard_photo_scenes(body: Dict) -> Optional[List[Dict]]:
    """Seal an ordered photo list into start/end scene pairs.

    Solution outlines are read on the server. Growth beats are the caller's
    storyboard lines; the reference sentence is still written here.
    """
    frames = body.get("photo_frames")
    if not isinstance(frames, list) or len(frames) < 2:
        return None
    from services.solution_video_blueprints import SOLUTION_OUTLINES
    from services.storyboard_editor import StoryboardValidationError, compose_photo_scenes

    sealed = []
    for item in frames:
        if not isinstance(item, dict):
            raise StoryboardValidationError("Each photo must be an object.")
        sealed.append(_seal_storyboard_reference(item))
    source = str(body.get("prompt_source") or "solution").strip().lower()
    if source == "solution":
        key = str(body.get("solution_key") or "").strip()
        outline = SOLUTION_OUTLINES.get(key)
        if outline is None:
            raise StoryboardValidationError(
                f"Unknown solution {key!r}. Supported: {sorted(SOLUTION_OUTLINES)}."
            )
        beats = list(outline.get("bullets") or [])
    elif source == "growth":
        raw_beats = body.get("beats")
        if not isinstance(raw_beats, list) or not any(str(item or "").strip() for item in raw_beats):
            raise StoryboardValidationError(
                "Growth photo-to-photo needs the campaign storyboard lines."
            )
        beats = [str(item).strip() for item in raw_beats if str(item or "").strip()]
    else:
        raise StoryboardValidationError("prompt_source must be 'solution' or 'growth'.")
    provider = str(body.get("provider") or "replicate")
    model = str(body.get("provider_model") or "")
    evolink = False
    if str(provider).strip().lower() == "kling":
        try:
            from services.media_generation_service import get_media_generation_service
            evolink = bool(get_media_generation_service()._kling_use_evolink_profile(model))
        except Exception:
            evolink = False
    requested = body.get("duration_seconds")
    if requested in ("", None, "engine"):
        requested = None
    return compose_photo_scenes(
        sealed,
        beats,
        provider=provider,
        model=model,
        requested_duration=requested,
        evolink=evolink and str(model).lower().startswith(("kling-v3", "kling-o1", "kling-o3")),
    )


def handle_storyboard_create(session: Optional[Dict], body: Dict) -> Tuple[int, Dict]:
    """POST /api/admin/media/storyboards — create a storyboard from a script."""
    auth_error = _require_admin_or_media(session)
    if auth_error:
        return auth_error
    try:
        from services.storyboard_editor import get_storyboard_editor
        opening = None
        if isinstance(body.get("opening_reference"), dict):
            opening = _seal_storyboard_reference(body["opening_reference"])
        photo_scenes = _storyboard_photo_scenes(body)
        scenes = photo_scenes
        if scenes is None and isinstance(body.get("scenes"), list):
            scenes = _prepare_storyboard_scenes(body["scenes"])
        script = str(body.get("script") or "")
        if photo_scenes:
            opening = photo_scenes[0].get("chosen_reference") or opening
            if not script.strip():
                script = "\n\n".join(str(scene.get("script") or "") for scene in photo_scenes)
        board = get_storyboard_editor().create(
            title=str(body.get("title") or ""),
            purpose=str(body.get("purpose") or "advertisement"),
            script=script,
            scenes=scenes,
            opening_reference=opening,
            provider=str(body.get("provider") or "replicate"),
            provider_model=str(body.get("provider_model") or ""),
            aspect_ratio=str(body.get("aspect_ratio") or "16:9"),
            resolution=str(body.get("resolution") or "720p"),
            campaign_id=str(body.get("campaign_id") or ""),
            surface=str(body.get("surface") or "video-agents"),
            created_by=_storyboard_actor(session),
        )
        return 201, {"storyboard": _storyboard_view(board, include_media=True)}
    except Exception as exc:
        return _storyboard_error(exc)


def handle_storyboard_update(session: Optional[Dict], storyboard_id: str, body: Dict) -> Tuple[int, Dict]:
    auth_error = _require_admin_or_media(session)
    if auth_error:
        return auth_error
    try:
        from services.storyboard_editor import get_storyboard_editor
        kwargs: Dict[str, Any] = {
            "expected_sha256": str(body.get("expected_sha256") or ""),
        }
        for key in (
            "title", "purpose", "script", "provider", "provider_model",
            "aspect_ratio", "resolution", "campaign_id",
        ):
            if key in body:
                kwargs[key] = body.get(key)
        if "opening_reference" in body and isinstance(body.get("opening_reference"), dict):
            raw_ref = body["opening_reference"]
            if raw_ref.get("asset_id") or raw_ref.get("data_url"):
                kwargs["opening_reference"] = _seal_storyboard_reference(raw_ref)
            else:
                from services.storyboard_editor import _empty_reference
                kwargs["opening_reference"] = _empty_reference()
        photo_scenes = _storyboard_photo_scenes(body)
        if photo_scenes:
            kwargs["scenes"] = photo_scenes
            kwargs["opening_reference"] = photo_scenes[0].get("chosen_reference")
            kwargs["remove_sealed"] = bool(body.get("remove_sealed"))
            if body.get("script") is None:
                kwargs["script"] = "\n\n".join(
                    str(scene.get("script") or "") for scene in photo_scenes
                )
        elif "scenes" in body:
            kwargs["scenes"] = _prepare_storyboard_scenes(body.get("scenes"))
            kwargs["remove_sealed"] = bool(body.get("remove_sealed"))
        board = get_storyboard_editor().update(storyboard_id, **kwargs)
        return 200, {"storyboard": _storyboard_view(board, include_media=True)}
    except Exception as exc:
        return _storyboard_error(exc)


def handle_storyboard_scene_reference(
    session: Optional[Dict], storyboard_id: str, index: str, body: Dict,
) -> Tuple[int, Dict]:
    auth_error = _require_admin_or_media(session)
    if auth_error:
        return auth_error
    try:
        from services.storyboard_editor import get_storyboard_editor
        mode = str(body.get("reference_mode") or "chosen").strip().lower()
        chosen = None
        if mode == "chosen":
            chosen = _seal_storyboard_reference(body.get("chosen_reference") or body)
        board = get_storyboard_editor().set_scene_reference(
            storyboard_id,
            int(index),
            expected_sha256=str(body.get("expected_sha256") or ""),
            reference_mode=mode,
            chosen_reference=chosen,
        )
        return 200, {"storyboard": _storyboard_view(board, include_media=True)}
    except Exception as exc:
        return _storyboard_error(exc)


def _submit_storyboard_scene(params: Dict) -> Dict:
    """Submit one scene on the growth-agent media job path.

    The job is the same record the growth agent polls and saves into the
    media library. Replicate is not swapped for another provider here.
    """
    from services.media_generation_service import MediaGenerationError
    from services.storyboard_editor import StoryboardProviderError

    portal = _portal_module()
    provider = str(params.get("provider") or "replicate").strip().lower() or "replicate"
    model = str(params.get("provider_model") or "").strip()
    provider, error = portal.validate_media_video_provider_selection(provider, model)
    if error:
        raise StoryboardProviderError(error, provider=provider, provider_model=model)
    if provider == "replicate":
        model = portal.solution_replicate_model(model)
    callback_base = portal.configured_media_callback_base_url()
    poll_mode = portal.resolve_media_video_completion_mode(params.get("poll_mode"), callback_base)
    metadata = params.get("metadata") if isinstance(params.get("metadata"), dict) else {}
    scene_index = int(metadata.get("scene_index") or 1)
    try:
        job = portal.create_media_video_job(
            campaign_id=str(params.get("campaign_id") or metadata.get("storyboard_id") or ""),
            blueprint_index=max(scene_index - 1, 0),
            blueprint={"title": params.get("title") or "Storyboard scene", "format": params.get("aspect_ratio") or "16:9"},
            requested_by=str(params.get("submitted_by") or "admin"),
            provider=provider,
            callback_base_url=callback_base,
            provider_model=model,
            image_data_url=str(params.get("image_data_url") or ""),
            end_image_data_url=str(params.get("end_image_data_url") or ""),
            auto_publish_to_hero=False,
            prompt_override=str(params.get("prompt_override") or ""),
            duration_seconds=int(params.get("duration_seconds") or 8),
            aspect_ratio=str(params.get("aspect_ratio") or "16:9"),
            resolution=str(params.get("resolution") or "720p"),
            submit_inline=True,
        )
    except MediaGenerationError as exc:
        raise StoryboardProviderError(str(exc), provider=provider) from exc
    delay = 30 if poll_mode == "webhook" else 1
    portal.start_media_job_polling(job["id"], delay_seconds=delay)
    return job


def _storyboard_connection(provider: str, model: str) -> Tuple[bool, str, str]:
    """Whether the selected provider is the one the growth agent would accept."""
    portal = _portal_module()
    selected = str(provider or "replicate").strip().lower() or "replicate"
    try:
        name, error = portal.validate_media_video_provider_selection(selected, model)
    except Exception as exc:
        return False, selected, str(exc)
    return (not error), name, error


def handle_storyboard_render(
    session: Optional[Dict], storyboard_id: str, index: str, body: Dict,
) -> Tuple[int, Dict]:
    """POST .../scenes/{index}/render — one growth-agent scene, chained still in."""
    auth_error = _require_admin_or_media(session)
    if auth_error:
        return auth_error
    try:
        from services.storyboard_editor import get_storyboard_editor
        editor = get_storyboard_editor()
        current = editor.get(storyboard_id)
        provider = str(body.get("provider") or current.get("provider") or "replicate")
        model = str(body.get("provider_model") or current.get("provider_model") or "").strip()
        connected, provider_name, provider_error = _storyboard_connection(provider, model)
        evolink = False
        if provider_name == "kling":
            try:
                from services.media_generation_service import get_media_generation_service
                evolink = bool(get_media_generation_service()._kling_use_evolink_profile(model))
            except Exception:
                evolink = False
        result = editor.render_scene(
            storyboard_id,
            int(index),
            expected_sha256=str(body.get("expected_sha256") or ""),
            submitter=_submit_storyboard_scene,
            provider=provider_name,
            provider_connected=connected,
            provider_error=provider_error,
            provider_model=model,
            submitted_by=_storyboard_actor(session),
            evolink=evolink and str(model).lower().startswith(("kling-v3", "kling-o1", "kling-o3")),
        )
        return 201, {
            "storyboard": _storyboard_view(result["storyboard"], include_media=True),
            "job": result.get("job") or {},
        }
    except Exception as exc:
        return _storyboard_error(exc)


def handle_storyboard_render_next(session: Optional[Dict], storyboard_id: str, body: Dict) -> Tuple[int, Dict]:
    auth_error = _require_admin_or_media(session)
    if auth_error:
        return auth_error
    try:
        from services.storyboard_editor import get_storyboard_editor
        editor = get_storyboard_editor()
        board = editor.get(storyboard_id)
        index = editor.next_scene_index(board)
        if index is None:
            return 200, {
                "storyboard": _storyboard_view(board, include_media=True),
                "job": None,
                "message": "No scene is waiting to render.",
            }
        return handle_storyboard_render(session, storyboard_id, str(index), body)
    except Exception as exc:
        return _storyboard_error(exc)


def _refresh_growth_video_job(job_id: str) -> Optional[Dict]:
    """Poll the growth-agent job once so a finished provider file is saved."""
    portal = _portal_module()
    jobs = getattr(portal, "MEDIA_PROCESSING_JOBS", {}) or {}
    job = jobs.get(job_id) if isinstance(jobs, dict) else None
    if not isinstance(job, dict):
        return None
    status = str(job.get("status") or "").strip().lower()
    if status not in {"completed", "failed", "cancelled"} and str(job.get("provider_job_id") or "").strip():
        portal.poll_media_video_job_once(job_id)
        job = (getattr(portal, "MEDIA_PROCESSING_JOBS", {}) or {}).get(job_id)
    return job if isinstance(job, dict) else None


def _scene_video_file(asset: Dict) -> Tuple[str, str]:
    """Return ``(path, sha256)`` after the file bytes match the library checksum."""
    portal = _portal_module()
    file_path = str(asset.get("file_path") or "").strip()
    within = getattr(portal, "_media_path_within_storage", None)
    if (
        not file_path
        or not os.path.isfile(file_path)
        or not callable(within)
        or not within(file_path)
    ):
        return "", ""
    digest = portal._compute_file_checksum(file_path)
    expected = str(asset.get("checksum") or "").strip().lower()
    if expected and expected != digest:
        return "", digest
    return file_path, digest


def handle_storyboard_sync(
    session: Optional[Dict], storyboard_id: str, index: str, body: Dict,
) -> Tuple[int, Dict]:
    """Copy the growth-agent job onto the scene and seal its ending still.

    The still comes from the checksummed library file. A mismatch is reported
    and the chain is not advanced.
    """
    auth_error = _require_admin_or_media(session)
    if auth_error:
        return auth_error
    try:
        from services.storyboard_editor import extract_last_frame_png, get_storyboard_editor
        editor = get_storyboard_editor()
        board = editor.get(storyboard_id)
        number = int(index)
        scene = next(
            (item for item in board.get("scenes") or [] if int(item.get("index") or 0) == number),
            None,
        )
        if scene is None:
            return 404, {"error": f"Scene {number} was not found."}
        job_id = str(scene.get("video_job_id") or "")
        if not job_id:
            return 409, {"error": "This scene has no video job yet."}
        job = _refresh_growth_video_job(job_id)
        if job is None and VIDEO_AGENTS_AVAILABLE:
            job = get_video_agents_service().poll_job(job_id)
        if job is None:
            return 404, {"error": f"Job {job_id!r} not found"}
        status = str(job.get("status") or "")
        asset_id = str(job.get("generated_asset_id") or "")
        if status == "completed" and asset_id and not (scene.get("end_screenshot") or {}).get("sha256"):
            portal = _portal_module()
            asset = (getattr(portal, "MEDIA_ASSETS", {}) or {}).get(asset_id)
            if not isinstance(asset, dict) or str(asset.get("type") or "") != "video":
                return 409, {"error": "The finished scene was not saved in the media library."}
            file_path, digest = _scene_video_file(asset)
            library = str(asset.get("checksum") or "").strip().lower()
            if not file_path or (library and digest != library):
                return 409, {
                    "error": "Scene video checksum does not match the media library. The file was not changed.",
                    "expected_sha256": library,
                    "actual_sha256": digest,
                }
            frame = extract_last_frame_png(file_path)
            updated = editor.seal_rendered_scene(
                storyboard_id,
                number,
                expected_sha256=str(body.get("expected_sha256") or ""),
                video_job_id=job_id,
                asset_id=asset_id,
                asset_sha256=digest,
                image_bytes=frame,
            )
            return 200, {
                "storyboard": _storyboard_view(updated, include_media=True),
                "job": {
                    "id": job.get("id") or job_id,
                    "status": "completed",
                    "generated_asset_id": asset_id,
                    "media_sha256": digest,
                },
                "sealed": True,
            }
        updated = editor.note_job_status(
            storyboard_id,
            number,
            expected_sha256=str(body.get("expected_sha256") or ""),
            job_status=status,
            job_id=str(job.get("id") or job_id),
        )
        return 200, {
            "storyboard": _storyboard_view(updated, include_media=True),
            "job": {
                "id": job.get("id") or job_id,
                "status": status,
                "error": job.get("error") or "",
                "generated_asset_id": asset_id,
            },
            "sealed": False,
        }
    except Exception as exc:
        return _storyboard_error(exc)


def handle_storyboard_end_frame(
    session: Optional[Dict], storyboard_id: str, index: str, body: Dict,
) -> Tuple[int, Dict]:
    """Seal the ending screenshot from the rendered video, or from a supplied still of it."""
    auth_error = _require_admin_or_media(session)
    if auth_error:
        return auth_error
    try:
        from services.storyboard_editor import (
            decode_image_data_url,
            extract_last_frame_png,
            get_storyboard_editor,
        )
        editor = get_storyboard_editor()
        board = editor.get(storyboard_id)
        number = int(index)
        scene = next(
            (item for item in board.get("scenes") or [] if int(item.get("index") or 0) == number),
            None,
        )
        if scene is None:
            return 404, {"error": f"Scene {number} was not found."}
        job_id = str(body.get("video_job_id") or scene.get("video_job_id") or "").strip()
        image_data_url = str(body.get("image_data_url") or "").strip()
        library_asset_id = ""
        library_digest = ""
        if image_data_url:
            raw, mime = decode_image_data_url(image_data_url)
            source = "supplied"
        else:
            if not job_id:
                return 409, {"error": "This scene has no video job to capture."}
            job = _refresh_growth_video_job(job_id)
            library_path = ""
            if isinstance(job, dict) and str(job.get("generated_asset_id") or ""):
                asset = (getattr(_portal_module(), "MEDIA_ASSETS", {}) or {}).get(job.get("generated_asset_id"))
                if isinstance(asset, dict):
                    library_path, digest = _scene_video_file(asset)
                    library_sha = str(asset.get("checksum") or "").strip().lower()
                    if not library_path or (library_sha and digest != library_sha):
                        return 409, {
                            "error": "Scene video checksum does not match the media library. The file was not changed.",
                        }
                    library_asset_id = str(job.get("generated_asset_id") or "")
                    library_digest = digest
            if library_path:
                raw = extract_last_frame_png(library_path)
            else:
                if not VIDEO_AGENTS_AVAILABLE:
                    return 503, {"error": "Video agents service not available"}
                if job is None:
                    job = get_video_agents_service().poll_job(job_id)
                if job is None:
                    return 404, {"error": f"Job {job_id!r} not found"}
                if str(job.get("status") or "") != "completed":
                    return 409, {"error": "Scene video is not completed, so there is no ending screenshot yet."}
                import tempfile
                tmp = tempfile.NamedTemporaryFile(suffix=".mp4", delete=False)
                tmp_path = tmp.name
                tmp.close()
                try:
                    get_video_agents_service().download_job_video(job_id, stream_to_path=tmp_path)
                    raw = extract_last_frame_png(tmp_path)
                finally:
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass
            mime = "image/png"
            source = "extracted"
        if library_asset_id and library_digest:
            # The library file is checksummed, so seal it with the still and
            # leave the scene ready to join a film.
            updated = editor.seal_rendered_scene(
                storyboard_id,
                number,
                expected_sha256=str(body.get("expected_sha256") or ""),
                video_job_id=job_id,
                asset_id=library_asset_id,
                asset_sha256=library_digest,
                image_bytes=raw,
                image_mime=mime,
                source=source,
            )
        else:
            updated = editor.record_end_frame(
                storyboard_id,
                number,
                expected_sha256=str(body.get("expected_sha256") or ""),
                video_job_id=job_id,
                image_bytes=raw,
                image_mime=mime,
                claimed_sha256=str(body.get("sha256") or ""),
                source=source,
            )
        return 200, {"storyboard": _storyboard_view(updated, include_media=True)}
    except Exception as exc:
        return _storyboard_error(exc)


def handle_storyboard_assemble(session: Optional[Dict], storyboard_id: str, body: Dict) -> Tuple[int, Dict]:
    """Join sealed scene files into one checksummed film. Scene files stay put."""
    auth_error = _require_admin_or_media(session)
    if auth_error:
        return auth_error
    asset_id = ""
    try:
        from services.storyboard_editor import concatenate_videos, get_storyboard_editor
        editor = get_storyboard_editor()
        board = editor.get(storyboard_id)
        scenes = list(board.get("scenes") or [])
        portal = _portal_module()
        paths = []
        digests = []
        duration = 0
        for scene in scenes:
            if str(scene.get("status") or "") != "ready" or not scene.get("media_asset_id"):
                return 409, {
                    "error": f"Scene {scene.get('index')} is not sealed in the media library.",
                }
            asset = (getattr(portal, "MEDIA_ASSETS", {}) or {}).get(scene.get("media_asset_id"))
            if not isinstance(asset, dict) or str(asset.get("type") or "") != "video":
                return 409, {"error": f"Scene {scene.get('index')} video is not in the media library."}
            file_path, digest = _scene_video_file(asset)
            expected = str(scene.get("media_sha256") or "").strip().lower()
            library = str(asset.get("checksum") or "").strip().lower()
            if not file_path or digest != expected or (library and library != digest):
                return 409, {
                    "error": (
                        f"Scene {scene.get('index')} checksum does not match the file on disk. "
                        "The film was not assembled and the file was not changed."
                    ),
                    "expected_sha256": expected,
                    "actual_sha256": digest,
                }
            paths.append(file_path)
            digests.append(digest)
            duration += int(scene.get("duration_seconds") or 0)
        payload = concatenate_videos(paths)
        stored = portal.store_checksummed_video_file(
            name=f"{board.get('title') or 'Storyboard'} film.mp4",
            payload=payload,
            uploaded_by=_storyboard_actor(session),
            duration=duration,
            metadata={
                "generated_from": "storyboard_film",
                "storyboard_id": board.get("id"),
                "scene_sha256": digests,
                "scene_asset_ids": [scene.get("media_asset_id") for scene in scenes],
                "provider": board.get("provider") or "replicate",
            },
        )
        asset_id = str(stored.get("id") or "")
        film_sha = str(stored.get("checksum") or "")
        if film_sha != portal.compute_media_checksum(payload):
            portal.discard_new_media_asset(asset_id)
            return 409, {"error": "Joined film checksum does not match the bytes that were stored."}
        updated = editor.record_film(
            storyboard_id,
            expected_sha256=str(body.get("expected_sha256") or ""),
            asset_id=asset_id,
            sha256=film_sha,
            byte_length=len(payload),
            scene_sha256=digests,
        )
        return 201, {
            "storyboard": _storyboard_view(updated, include_media=True),
            "film": updated.get("film") or {},
            "asset_id": asset_id,
        }
    except Exception as exc:
        if asset_id:
            try:
                _portal_module().discard_new_media_asset(asset_id)
            except Exception:
                logger.exception("storyboard film cleanup failed")
        return _storyboard_error(exc)


def handle_storyboard_share(session: Optional[Dict], storyboard_id: str, body: Dict) -> Tuple[int, Dict]:
    """Assign the sealed film to a login, solutions, or disclaimer slot.

    Uses the same design-document seal as the media dashboard. The video
    bytes are not rewritten. A failed seal restores the previous document.
    """
    auth_error = _require_admin_or_media(session)
    if auth_error:
        return auth_error
    try:
        from services.storyboard_editor import get_storyboard_editor
        editor = get_storyboard_editor()
        board = editor.get(storyboard_id)
        film = board.get("film") if isinstance(board.get("film"), dict) else {}
        asset_id = str(film.get("asset_id") or "")
        film_sha = str(film.get("sha256") or "")
        if not asset_id or not film_sha:
            return 409, {"error": "Assemble the film before sharing it."}
        slot = str(body.get("slot") or "").strip()
        portal = _portal_module()
        slots = getattr(portal, "MEDIA_PLACEMENT_SLOTS", {}) or {}
        if slots.get(slot) != "video":
            return 400, {"error": "That placement does not accept a video."}
        asset = (getattr(portal, "MEDIA_ASSETS", {}) or {}).get(asset_id)
        if not isinstance(asset, dict) or str(asset.get("type") or "") != "video":
            return 409, {"error": "The sealed film is not in the media library."}
        file_path, digest = _scene_video_file(asset)
        library = str(asset.get("checksum") or "").strip().lower()
        if not file_path or digest != film_sha or (library and library != digest):
            return 409, {
                "error": "Film checksum does not match the media library. The placement was not changed.",
                "expected_sha256": film_sha,
                "actual_sha256": digest,
            }
        try:
            previous = portal._snapshot_design_settings()
        except Exception:
            return 503, {"error": "Design settings could not be stored durably"}
        settings = portal.DESIGN_SETTINGS
        settings[slot] = asset_id
        if slot == "hero_video_id":
            settings["video_url"] = portal.get_media_asset_playback_url(asset_id)
        settings["updated_at"] = portal.datetime.now().isoformat()
        settings["updated_by"] = _storyboard_actor(session)
        if not portal.seal_design_settings(force=True):
            portal._restore_design_settings(previous)
            return 503, {"error": "Design settings could not be stored durably"}
        try:
            updated = editor.note_placement(
                storyboard_id,
                expected_sha256=str(body.get("expected_sha256") or ""),
                slot=slot,
                asset_id=asset_id,
                film_sha256=film_sha,
            )
        except Exception:
            portal._restore_design_settings(previous)
            if not portal.seal_design_settings(force=True):
                return 503, {
                    "error": "The placement was not recorded, and the previous design could not be restored.",
                }
            raise
        return 200, {
            "storyboard": _storyboard_view(updated, include_media=True),
            "slot": slot,
            "asset_id": asset_id,
            "film_sha256": film_sha,
        }
    except Exception as exc:
        return _storyboard_error(exc)


def dispatch_storyboard_get(path: str, session: Optional[Dict]) -> Optional[Tuple[int, Dict]]:
    tail = _storyboard_tail(path)
    if tail is None:
        return None
    if tail == []:
        return handle_storyboard_list(session)
    if len(tail) == 1:
        return handle_storyboard_get(session, tail[0])
    if len(tail) == 2 and tail[1] == "slide":
        return handle_storyboard_slide(session, tail[0])
    if len(tail) == 2 and tail[1] == "verify":
        return handle_storyboard_verify(session, tail[0])
    return 404, {"error": "Storyboard route was not found."}


def dispatch_storyboard_post(path: str, session: Optional[Dict], body: Dict) -> Optional[Tuple[int, Dict]]:
    tail = _storyboard_tail(path)
    if tail is None:
        return None
    body = body if isinstance(body, dict) else {}
    if tail == []:
        return handle_storyboard_create(session, body)
    if len(tail) == 1:
        return handle_storyboard_update(session, tail[0], body)
    if len(tail) == 2 and tail[1] == "verify":
        return handle_storyboard_verify(session, tail[0])
    if len(tail) == 2 and tail[1] == "render-next":
        return handle_storyboard_render_next(session, tail[0], body)
    if len(tail) == 2 and tail[1] == "assemble":
        return handle_storyboard_assemble(session, tail[0], body)
    if len(tail) == 2 and tail[1] == "share":
        return handle_storyboard_share(session, tail[0], body)
    if len(tail) == 4 and tail[1] == "scenes" and tail[3] == "reference":
        return handle_storyboard_scene_reference(session, tail[0], tail[2], body)
    if len(tail) == 4 and tail[1] == "scenes" and tail[3] == "render":
        return handle_storyboard_render(session, tail[0], tail[2], body)
    if len(tail) == 4 and tail[1] == "scenes" and tail[3] == "sync":
        return handle_storyboard_sync(session, tail[0], tail[2], body)
    if len(tail) == 4 and tail[1] == "scenes" and tail[3] == "end-frame":
        return handle_storyboard_end_frame(session, tail[0], tail[2], body)
    return 404, {"error": "Storyboard route was not found."}


# ============================================================================
# ROUTE DISPATCHER
# ============================================================================

def _crisis_role_guard(session: Optional[Dict]) -> Optional[Tuple[int, Dict]]:
    if not session:
        return 401, {"error": "Authentication required"}
    if str(session.get("role") or "").lower() != "admin":
        return 403, {"error": "Admin access required"}
    return None


def _crisis_admin_email(session: Dict) -> str:
    """Address that receives the drop-all code. Never taken from the request body."""
    username = str(session.get("username") or "").strip()
    user: Dict[str, Any] = {}
    try:
        user = _portal_module().USERS.get(username) or {}
    except Exception:
        user = {}
    if not isinstance(user, dict):
        user = {}
    email = str(user.get("email") or "").strip()
    if "@" in email:
        return email
    if "@" in username:
        return username
    configured = (os.environ.get("PHINS_CRISIS_OTP_EMAIL") or "").strip()
    if "@" in configured:
        return configured
    if str(os.environ.get("PHINS_TEST_MODE", "")).lower() in ("1", "true", "yes", "y"):
        safe = "".join(ch for ch in username if ch.isalnum() or ch in "._-") or "admin"
        return f"{safe}@phins.local"
    return ""


def handle_crisis_drop_request(
    session: Dict, client_ip: str, user_agent: str = "",
) -> Tuple[int, Dict]:
    """POST /api/security/crisis/drop-all/request — mint the crisis OTP."""
    denied = _crisis_role_guard(session)
    if denied:
        return denied
    if not OTP_SERVICE_AVAILABLE:
        return 503, {"error": "OTP security service not available"}
    email = _crisis_admin_email(session)
    if not email:
        return 409, {
            "error": "No crisis verification address is configured for this admin",
            "code": "crisis_contact_unavailable",
        }
    username = str(session.get("username") or "")
    service = get_otp_security_service()
    result = service.create_otp_verification(
        user_type="staff",
        user_id=username,
        email=email,
        purpose=OTPPurpose.CRISIS_LOCKDOWN,
        ip_address=client_ip,
        user_agent=user_agent,
        delivery_channel="email",
    )
    if not result.success:
        return 400, {
            "success": False,
            "error": result.message or "Could not issue a crisis code",
            "code": result.error_code,
        }
    try:
        from services.cyber_crisis import get_crisis_center
        get_crisis_center().bind_challenge(result.verification_id, username, email)
    except Exception:
        return 503, {"error": "Crisis control is unavailable", "code": "crisis_unavailable"}

    response_data, otp_code, _delivery = _prepare_otp_client_response(result.to_dict())
    sent = False
    send_error = None
    if otp_code:
        sent, send_error = _send_otp_via_channel(
            delivery_channel="email",
            otp_code=otp_code,
            expiry_seconds=int(response_data.get("expires_in_seconds") or 300),
            purpose="crisis_lockdown",
            email=email,
            phone=None,
            ip_address=client_ip,
            verification_id=result.verification_id,
        )
    response_data["notification_sent"] = bool(sent)
    response_data["purpose"] = "crisis_lockdown"
    response_data["requester_included"] = True
    if sent and send_error:
        response_data["notification_error"] = send_error
    if not sent and not _demo_otp_exposure_allowed():
        response_data["success"] = False
        response_data["error"] = "Unable to deliver the crisis code right now."
        response_data["code"] = "OTP_DELIVERY_FAILED"
        response_data.pop("demo_otp_code", None)
        return 503, response_data
    return 200, response_data


def handle_crisis_drop_confirm(
    session: Dict, body_data: Dict, client_ip: str,
) -> Tuple[int, Dict]:
    """POST /api/security/crisis/drop-all/confirm — OTP, then drop every session."""
    denied = _crisis_role_guard(session)
    if denied:
        return denied
    verification_id = str((body_data or {}).get("verification_id") or "").strip()
    otp_code = str((body_data or {}).get("otp_code") or "").strip()
    if not verification_id or not otp_code:
        return 400, {"error": "verification_id and otp_code are required"}
    email = _crisis_admin_email(session)
    if not email:
        return 409, {
            "error": "No crisis verification address is configured for this admin",
            "code": "crisis_contact_unavailable",
        }
    try:
        portal = _portal_module()
        result = portal.confirm_crisis_drop(
            username=str(session.get("username") or ""),
            email=email,
            verification_id=verification_id,
            otp_code=otp_code,
            ip_address=client_ip,
        )
    except Exception:
        logger.exception("crisis drop failed")
        return 503, {"error": "Crisis drop could not be completed", "code": "crisis_unavailable"}
    status = int(result.get("status") or (200 if result.get("ok") else 400))
    if result.get("ok"):
        public = {
            key: value for key, value in result.items()
            if key not in ("ok", "status")
        }
        return 200, public
    return status, {
        "error": result.get("error") or "Crisis drop was refused",
        "code": result.get("code"),
    }


def handle_cyber_autopilot_get(session: Dict) -> Tuple[int, Dict]:
    denied = _crisis_role_guard(session)
    if denied:
        return denied
    try:
        portal = _portal_module()
        assessment = portal._cyber_autopilot_tick()
    except Exception:
        logger.exception("cyber autopilot tick failed")
        return 503, {"error": "Autopilot assessment is unavailable"}
    if assessment.get("ok") is False:
        return int(assessment.get("status") or 503), {
            "error": assessment.get("error") or "Autopilot assessment is unavailable",
            "code": assessment.get("code"),
        }
    return 200, assessment


def handle_cyber_autopilot_post(session: Dict, body_data: Dict) -> Tuple[int, Dict]:
    denied = _crisis_role_guard(session)
    if denied:
        return denied
    try:
        from services.cyber_crisis import get_crisis_center
        center = get_crisis_center()
    except Exception:
        return 503, {"error": "Autopilot is unavailable"}
    action = str((body_data or {}).get("action") or "").strip().lower()
    actor = str(session.get("username") or "")
    if action == "reseal":
        target = str((body_data or {}).get("target") or "autopilot").strip().lower()
        if target == "journal":
            result = center.reseal_journal(actor)
        else:
            result = center.reseal_autopilot(actor)
        return 200, result
    result = center.set_autopilot_mode(str((body_data or {}).get("mode") or ""))
    if result.get("ok") is False:
        return int(result.get("status") or 400), {
            "error": result.get("error") or "Autopilot mode was refused",
            "code": result.get("code"),
        }
    return 200, result


def dispatch_get(path: str, session: Dict, query_params: Dict, client_ip: str) -> Optional[Tuple[int, Dict]]:
    """
    Dispatch GET requests to appropriate handlers.
    Returns (status_code, response_dict) or None if path not handled.
    """
    from web_portal.api_admin_ai_bi import dispatch_get as ai_bi_get
    ai_bi_result = ai_bi_get(path, session, query_params)
    if ai_bi_result is not None:
        return ai_bi_result

    storyboard_get = dispatch_storyboard_get(path, session)
    if storyboard_get is not None:
        return storyboard_get

    from web_portal.api_admin_desk import dispatch_get as desk_get
    desk_result = desk_get(path, session, query_params)
    if desk_result is not None:
        return desk_result

    if path == '/api/security/autopilot':
        return handle_cyber_autopilot_get(session)

    # Admin operations view over every registered software agent.
    if path == '/api/admin/ai-agents/health':
        return handle_ai_agents_health(session, query_params)

    # Read-only decision replay + recommend-only threshold proposal (A6).
    if path.startswith(AI_AGENTS_EVAL_PREFIX):
        return handle_ai_agent_eval(path[len(AI_AGENTS_EVAL_PREFIX):].strip('/'), session, query_params)

    # Aspire-Invest Israel-pilot identity (planning calculator — no PII).
    if path == '/api/pitch/aspire-identity':
        try:
            from services.aspire_scale_identity import (
                compute_aspire_identity, parse_identity_query,
            )
            kwargs = parse_identity_query(query_params or {})
            payload = compute_aspire_identity(**kwargs)
            if payload.get('error'):
                return 400, {'error': payload['error']}
            return 200, payload
        except (TypeError, ValueError) as exc:
            return 400, {'error': str(exc)}
        except Exception as exc:
            return 500, {'error': str(exc)}

    # Foundation invitations validation (public)
    # Support both query param (?code=XXX) and path param (/validate/XXX) formats
    # NOTE: /api/invitations/validate is handled in server.py for regular invitation codes
    # This only handles /api/foundation-invitations/validate for community foundation invites
    if path == '/api/foundation-invitations/validate':
        code = query_params.get('code', [''])[0]
        return handle_invitation_validate(code)
    
    # Handle path parameter format: /api/foundation-invitations/validate/{code}
    if path.startswith('/api/foundation-invitations/validate/'):
        code = path.split('/')[-1]
        return handle_invitation_validate(code)
    
    # Foundation list
    if path == '/api/foundations':
        return handle_foundations_list(session, query_params)
    
    # Foundation invitations for user
    if path == '/api/foundation-invitations':
        return handle_foundation_invitations_list(session)
    
    # Foundation ledger (NFT ledger for user)
    if path == '/api/foundation-ledger':
        return handle_foundation_ledger(session, query_params)
    
    # Comprehensive NFT ledger with all transaction types
    if path == '/api/foundation-ledger/comprehensive':
        return handle_comprehensive_ledger(session, query_params)
    
    # Vote statistics
    if path == '/api/foundation-votes/statistics':
        return handle_vote_statistics(session, query_params)
    
    # Wallet balance
    if path == '/api/foundation-wallet/balance':
        return handle_wallet_balance(session)
    
    # Foundation activity log
    if path == '/api/foundation-activity':
        return handle_foundation_activity_log(session, query_params)
    
    # Foundation billing dashboard - for customer dashboard integration
    if path == '/api/foundation-billing-dashboard':
        return handle_foundation_billing_dashboard(session, query_params)
    
    # Foundation persistence status (admin only)
    if path == '/api/foundations/persistence-status':
        return handle_foundation_persistence_status(session)
    
    # Contribution AI assessment
    if path == '/api/contribution-assessment':
        return handle_contribution_ai_assessment(session, query_params)
    
    # Contribution ledger (payment transactions)
    if path == '/api/contribution-ledger':
        return handle_contribution_ledger(session, query_params)
    
    # Admin: Contribution dashboard
    if path == '/api/admin/contribution-dashboard':
        return handle_admin_contribution_dashboard(session)
    
    # Accounting: Contribution dashboard
    if path == '/api/accounting/contribution-dashboard':
        return handle_accounting_contribution_dashboard(session)
    
    # Foundation-specific endpoints
    if path.startswith('/api/foundations/') and not path.startswith('/api/foundations/join'):
        parts = path.split('/')
        
        # /api/foundations/{id}
        if len(parts) == 4:
            foundation_id = parts[3]
            return handle_foundation_get(session, foundation_id)
        
        # /api/foundations/{id}/{resource}
        if len(parts) == 5:
            foundation_id = parts[3]
            resource = parts[4]
            
            if resource == 'members':
                return handle_foundation_members_list(session, foundation_id, query_params)
            elif resource == 'votes':
                return handle_foundation_votes_list(session, foundation_id, query_params)
            elif resource == 'claims':
                return handle_foundation_claims_list(session, foundation_id, query_params)
            elif resource == 'billing':
                return handle_foundation_billing(session, foundation_id)
            elif resource == 'report':
                return handle_foundation_report(session, foundation_id, query_params)
            elif resource == 'activities':
                return handle_foundation_activities(session, foundation_id, query_params)
            elif resource == 'messages':
                return handle_foundation_messages_list(session, foundation_id, query_params)
        
        # /api/foundations/{id}/export/{format}
        if len(parts) == 6 and parts[4] == 'export':
            foundation_id = parts[3]
            export_format = parts[5]
            
            if export_format == 'csv':
                return handle_foundation_csv_report(session, foundation_id, query_params)
        
        # /api/foundations/{id}/votes/{vote_id}
        if len(parts) == 6 and parts[4] == 'votes':
            foundation_id = parts[3]
            vote_id = parts[5]
            return handle_foundation_vote_get(session, foundation_id, vote_id)
        
        # /api/foundations/{id}/messages/{thread_id}
        if len(parts) == 6 and parts[4] == 'messages':
            foundation_id = parts[3]
            thread_id = parts[5]
            return handle_foundation_message_get(session, foundation_id, thread_id, query_params)
        
        # /api/foundations/{id}/members/{member_id}/billing
        if len(parts) == 7 and parts[4] == 'members' and parts[6] == 'billing':
            foundation_id = parts[3]
            member_user_id = parts[5]
            return handle_foundation_member_billing(session, foundation_id, member_user_id)
    
    # Admin: Foundation stats
    if path == '/api/admin/foundations/stats':
        return handle_admin_foundations_stats(session)
    
    # Admin: Foundation activity (legacy endpoint)
    if path == '/api/admin/foundations/activity':
        return handle_admin_all_activities(session, query_params)
    
    # Admin: All activities
    if path == '/api/admin/foundations/all-activities':
        return handle_admin_all_activities(session, query_params)
    
    # Admin: Foundation list
    if path == '/api/admin/foundations':
        return handle_admin_foundations_list(session, query_params)
    
    # Admin: Foundation specific activities
    if '/activities' in path and path.startswith('/api/admin/foundations/'):
        parts = path.split('/')
        # /api/admin/foundations/{id}/activities
        if len(parts) == 6 and parts[5] == 'activities':
            foundation_id = parts[4]
            return handle_admin_foundation_activities(session, foundation_id)
    
    # Admin: Foundation members
    if '/members' in path and path.startswith('/api/admin/foundations/'):
        parts = path.split('/')
        # /api/admin/foundations/{id}/members
        if len(parts) == 6 and parts[5] == 'members':
            foundation_id = parts[4]
            return handle_admin_foundation_members(session, foundation_id)
    
    # Admin: Foundation details
    if path.startswith('/api/admin/foundations/') and path.count('/') == 4:
        foundation_id = path.split('/')[-1]
        return handle_admin_foundation_get(session, foundation_id)
    

    # -------------------------------------------------------------------------
    # Video Agents: GET endpoints
    # -------------------------------------------------------------------------
    #
    # NOTE: The frontend path `/api/admin/media/video-jobs` is intentionally
    # NOT registered here.  It is owned by server.py, which is where the
    # actual job store (MEDIA_PROCESSING_JOBS) lives and where finalize +
    # checksum + media-asset persistence happens.  Hijacking it here would
    # return an empty in-memory _JobStore and the /video-agents.html
    # dashboard would lose visibility into completed videos.

    # GET /api/admin/media/video-agents/jobs — canonical, in-memory _JobStore
    if path == '/api/admin/media/video-agents/jobs':
        return handle_video_agents_jobs_list(session, query_params)

    # GET /api/admin/media/video-agents/jobs/{job_id}/download
    if path.startswith('/api/admin/media/video-agents/jobs/') and path.endswith('/download'):
        parts = path.split('/')
        # /api/admin/media/video-agents/jobs/{job_id}/download -> 8 parts
        if len(parts) == 8 and parts[7] == 'download':
            job_id = parts[6]
            return handle_video_job_download(session, job_id)

    # GET /api/admin/media/video-agents/jobs/{job_id}
    if path.startswith('/api/admin/media/video-agents/jobs/'):
        parts = path.split('/')
        # /api/admin/media/video-agents/jobs/{job_id} -> 7 parts
        if len(parts) == 7:
            job_id = parts[6]
            return handle_video_job_get(session, job_id)

    return None


def dispatch_post(path: str, session: Dict, body_data: Dict, client_ip: str, user_agent: str = "") -> Optional[Tuple[int, Dict]]:
    """
    Dispatch POST requests to appropriate handlers.
    Returns (status_code, response_dict) or None if path not handled.
    """
    from web_portal.api_admin_ai_bi import dispatch_post as ai_bi_post
    ai_bi_result = ai_bi_post(path, session, body_data)
    if ai_bi_result is not None:
        return ai_bi_result

    storyboard_post = dispatch_storyboard_post(path, session, body_data)
    if storyboard_post is not None:
        return storyboard_post

    from web_portal.api_admin_desk import dispatch_post as desk_post
    desk_result = desk_post(path, session, body_data)
    if desk_result is not None:
        return desk_result

    # Audited threshold promotion (A6) — the calibration loop's one mutating step.
    if path == AI_AGENTS_PROMOTE_PATH:
        return handle_ai_agent_threshold_promote(session, body_data)

    if path == '/api/security/crisis/drop-all/request':
        return handle_crisis_drop_request(session, client_ip, user_agent)

    if path == '/api/security/crisis/drop-all/confirm':
        return handle_crisis_drop_confirm(session, body_data, client_ip)

    if path == '/api/security/autopilot':
        return handle_cyber_autopilot_post(session, body_data)

    # Security: CAPTCHA
    if path == '/api/security/captcha':
        return handle_captcha_create(client_ip, body_data)
    
    if path == '/api/security/captcha/verify':
        return handle_captcha_verify(client_ip, body_data)
    
    # Security: OTP
    if path == '/api/security/otp/request':
        return handle_otp_request(client_ip, body_data, user_agent)
    
    if path == '/api/security/otp/verify':
        return handle_otp_verify(client_ip, body_data)
    
    if path == '/api/security/otp/resend':
        return handle_otp_resend(client_ip, body_data, user_agent)
    
    # Security: Login check
    if path == '/api/security/login/check':
        return handle_login_check(client_ip, body_data, user_agent)
    
    # Security: Branded welcome communication package
    if path == '/api/security/communications/welcome-report':
        return handle_security_welcome_report(session, body_data)
    
    # Foundation: Create
    if path == '/api/foundations':
        return handle_foundation_create(session, body_data)
    
    # Foundation: Join
    if path == '/api/foundations/join':
        return handle_foundation_join(session, body_data)
    
    # Foundation: Create backup (admin only)
    if path == '/api/foundations/backup':
        return handle_foundation_create_backup(session)
    
    # Wallet: Deposit
    if path == '/api/foundation-wallet/deposit':
        return handle_wallet_deposit(session, body_data)
    
    # Contribution document upload (supports up to 500MB)
    if path == '/api/contribution-documents/upload':
        return handle_contribution_document_upload(session, body_data)
    
    # Foundation-specific POST endpoints
    if path.startswith('/api/foundations/') and not path.startswith('/api/admin/'):
        parts = path.split('/')
        
        # /api/foundations/{id}/{action}
        if len(parts) == 5:
            foundation_id = parts[3]
            action = parts[4]
            
            if action == 'activate':
                return handle_foundation_activate(session, foundation_id)
            elif action == 'contribute':
                return handle_foundation_contribute(session, foundation_id, body_data)
            elif action == 'contribute-billing':
                return handle_contribution_with_billing(session, foundation_id, body_data)
            elif action == 'invite':
                return handle_foundation_invite(session, foundation_id, body_data)
            elif action == 'votes':
                return handle_foundation_vote_create(session, foundation_id, body_data)
            elif action == 'claims':
                return handle_foundation_claim_submit(session, foundation_id, body_data)
            elif action == 'messages':
                return handle_foundation_message_create(session, foundation_id, body_data)
        
        # /api/foundations/{id}/members/{member_id}/{action}
        if len(parts) == 7 and parts[4] == 'members':
            foundation_id = parts[3]
            member_id = parts[5]
            action = parts[6]
            
            if action == 'approve':
                return handle_foundation_member_approve(session, foundation_id, member_id)
            elif action == 'reject':
                return handle_foundation_member_reject(session, foundation_id, member_id, body_data)
            elif action == 'remove':
                return handle_foundation_member_remove(session, foundation_id, member_id, body_data)
            elif action == 'role':
                return handle_foundation_member_role(session, foundation_id, member_id, body_data)
        
        # /api/foundations/{id}/votes/{vote_id}/{action}
        if len(parts) == 7 and parts[4] == 'votes':
            foundation_id = parts[3]
            vote_id = parts[5]
            action = parts[6]
            
            if action == 'cast':
                return handle_foundation_vote_cast(session, foundation_id, vote_id, body_data)
            elif action == 'close':
                return handle_foundation_vote_close(session, foundation_id, vote_id)
            elif action == 'approve':
                return handle_foundation_vote_approve(session, foundation_id, vote_id)
        
        # /api/foundations/{id}/claims/{claim_id}/{action}
        if len(parts) == 7 and parts[4] == 'claims':
            foundation_id = parts[3]
            claim_id = parts[5]
            action = parts[6]
            
            if action == 'approve':
                return handle_foundation_claim_approve(session, foundation_id, claim_id, body_data)
        
        # /api/foundations/{id}/messages/{thread_id}/{action}
        if len(parts) == 7 and parts[4] == 'messages':
            foundation_id = parts[3]
            thread_id = parts[5]
            action = parts[6]
            
            if action == 'reply':
                return handle_foundation_message_reply(session, foundation_id, thread_id, body_data)
            elif action == 'close':
                return handle_foundation_message_close(session, foundation_id, thread_id)
    
    # Admin: Suspend foundation
    if path.endswith('/suspend') and path.startswith('/api/admin/foundations/'):
        foundation_id = path.split('/')[-2]
        return handle_admin_foundation_suspend(session, foundation_id)
    
    # Admin: Reject foundation
    if path.endswith('/reject') and path.startswith('/api/admin/foundations/'):
        foundation_id = path.split('/')[-2]
        return handle_admin_foundation_reject(session, foundation_id, body_data)
    
    # Admin: Activate foundation
    if path.endswith('/activate') and path.startswith('/api/admin/foundations/'):
        foundation_id = path.split('/')[-2]
        return handle_admin_foundation_activate(session, foundation_id)
    
    # Admin: Process pipeline
    if path.endswith('/process-pipeline') and path.startswith('/api/admin/foundations/'):
        foundation_id = path.split('/')[-2]
        return handle_admin_foundation_process_pipeline(session, foundation_id, body_data)
    
    # Admin: Update member photo
    if '/members/' in path and path.endswith('/photo') and path.startswith('/api/admin/foundations/'):
        parts = path.split('/')
        # /api/admin/foundations/{fid}/members/{mid}/photo
        if len(parts) == 8 and parts[5] == 'members' and parts[7] == 'photo':
            foundation_id = parts[4]
            member_id = parts[6]
            return handle_admin_foundation_member_photo(session, foundation_id, member_id, body_data)
    

    # -------------------------------------------------------------------------
    # Video Agents: POST endpoints
    # -------------------------------------------------------------------------

    # POST /api/admin/media/video-providers — provider capabilities
    if path == '/api/admin/media/video-providers':
        return handle_video_providers(session)

    # POST /api/admin/media/video-agents/submit — submit single job
    if path == '/api/admin/media/video-agents/submit':
        return handle_video_jobs_submit(session, body_data)

    # POST /api/admin/media/video-jobs/batch — submit batch (frontend-used path)
    if path == '/api/admin/media/video-jobs/batch':
        return handle_video_jobs_batch(session, body_data)

    # POST /api/admin/media/video-jobs/retry — retry failed job
    if path == '/api/admin/media/video-jobs/retry':
        return handle_video_jobs_retry(session, body_data)

    # POST /api/admin/media/video-jobs/cancel — cancel job
    if path == '/api/admin/media/video-jobs/cancel':
        return handle_video_jobs_cancel(session, body_data)

    # POST /api/admin/media/video-agents/jobs/{job_id}/webhook — provider webhook callback
    if path.startswith('/api/admin/media/video-agents/jobs/') and path.endswith('/webhook'):
        parts = path.split('/')
        # /api/admin/media/video-agents/jobs/{job_id}/webhook -> 8 parts
        if len(parts) == 8 and parts[7] == 'webhook':
            job_id = parts[6]
            return handle_video_webhook(session, job_id, body_data)

    return None


def dispatch_put(path: str, session: Dict, body_data: Dict, client_ip: str, user_agent: str = "") -> Optional[Tuple[int, Dict]]:
    """
    Dispatch PUT requests to appropriate handlers.
    Returns (status_code, response_dict) or None if path not handled.
    """
    # Admin: Update member details
    if '/members/' in path and path.startswith('/api/admin/foundations/'):
        parts = path.split('/')
        # /api/admin/foundations/{fid}/members/{mid}
        if len(parts) == 7 and parts[5] == 'members':
            foundation_id = parts[4]
            member_id = parts[6]
            return handle_admin_foundation_member_update(session, foundation_id, member_id, body_data)

    return None
