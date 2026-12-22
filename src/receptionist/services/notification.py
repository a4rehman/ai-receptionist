import asyncio
import smtplib
import uuid
from abc import ABC, abstractmethod
from datetime import UTC, datetime
from email.message import EmailMessage

import httpx
import structlog

from receptionist.config import get_settings
from receptionist.db.models import (
    Appointment,
    Notification,
    NotificationChannel,
    NotificationStatus,
)
from receptionist.utils.pii import redact_pii

logger = structlog.get_logger()


class BaseNotificationProvider(ABC):
    channel: str = "base"

    @property
    def configured(self) -> bool:
        return False

    @abstractmethod
    async def send(self, recipient: str, content: str, **kwargs) -> bool:
        """Deliver a message. Return True on success, False when unconfigured.

        Raise on transport errors so the caller can record the failure reason.
        """


class EmailProvider(BaseNotificationProvider):
    channel = "email"

    @property
    def configured(self) -> bool:
        return bool(get_settings().smtp_host)

    async def send(self, recipient: str, content: str, subject: str | None = None, **kwargs) -> bool:
        settings = get_settings()
        subject = subject or "Appointment Notification"
        if settings.dry_run:
            logger.info(
                "notification_dry_run",
                channel=self.channel,
                recipient=redact_pii(recipient),
                preview=redact_pii(content[:100]),
            )
            return True
        if not self.configured:
            logger.error("notification_provider_not_configured", channel=self.channel)
            return False
        await asyncio.to_thread(self._send_sync, settings, recipient, subject, content)
        return True

    @staticmethod
    def _send_sync(settings, recipient: str, subject: str, content: str) -> None:
        message = EmailMessage()
        message["From"] = settings.smtp_from or settings.smtp_user
        message["To"] = recipient
        message["Subject"] = subject
        message.set_content(content)

        host, port = settings.smtp_host, settings.smtp_port
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=10) as server:
                if settings.smtp_user:
                    server.login(settings.smtp_user, settings.smtp_password)
                server.send_message(message)
            return

        with smtplib.SMTP(host, port, timeout=10) as server:
            server.ehlo()
            try:
                server.starttls()
                server.ehlo()
            except smtplib.SMTPNotSupportedError:
                logger.warning("smtp_starttls_unsupported", host=host)
                if settings.smtp_user:
                    raise RuntimeError(
                        "SMTP server does not support TLS; refusing to send the password unencrypted"
                    ) from None
            if settings.smtp_user:
                server.login(settings.smtp_user, settings.smtp_password)
            server.send_message(message)


class SMSProvider(BaseNotificationProvider):
    channel = "sms"

    @property
    def configured(self) -> bool:
        settings = get_settings()
        return bool(
            settings.twilio_account_sid
            and settings.twilio_auth_token
            and settings.twilio_from_number
        )

    async def send(self, recipient: str, content: str, **kwargs) -> bool:
        settings = get_settings()
        if settings.dry_run:
            logger.info(
                "notification_dry_run",
                channel=self.channel,
                recipient=redact_pii(recipient),
                preview=redact_pii(content[:100]),
            )
            return True
        if not self.configured:
            logger.error("notification_provider_not_configured", channel=self.channel)
            return False

        url = (
            "https://api.twilio.com/2010-04-01/Accounts/"
            f"{settings.twilio_account_sid}/Messages.json"
        )
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(
                url,
                data={
                    "From": settings.twilio_from_number,
                    "To": recipient,
                    "Body": content,
                },
                auth=(settings.twilio_account_sid, settings.twilio_auth_token),
            )
            response.raise_for_status()
        return True


class WhatsAppProvider(BaseNotificationProvider):
    channel = "whatsapp"

    @property
    def configured(self) -> bool:
        settings = get_settings()
        return bool(settings.whatsapp_token and settings.whatsapp_phone_number_id)

    async def send(self, recipient: str, content: str, **kwargs) -> bool:
        settings = get_settings()
        if settings.dry_run:
            logger.info(
                "notification_dry_run",
                channel=self.channel,
                recipient=redact_pii(recipient),
                preview=redact_pii(content[:100]),
            )
            return True
        if not self.configured:
            logger.error("notification_provider_not_configured", channel=self.channel)
            return False

        url = f"{settings.whatsapp_api_url}/{settings.whatsapp_phone_number_id}/messages"
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(
                url,
                headers={"Authorization": f"Bearer {settings.whatsapp_token}"},
                json={
                    "messaging_product": "whatsapp",
                    "to": recipient,
                    "type": "text",
                    "text": {"body": content},
                },
            )
            response.raise_for_status()
        return True


class NotificationService:
    def __init__(self, session, providers: dict[NotificationChannel, BaseNotificationProvider] | None = None):
        self.session = session
        self.providers = providers if providers is not None else {
            NotificationChannel.EMAIL: EmailProvider(),
            NotificationChannel.SMS: SMSProvider(),
            NotificationChannel.WHATSAPP: WhatsAppProvider(),
        }

    async def send_notification(
        self,
        tenant_id: str,
        notification_type: str,
        channel: NotificationChannel,
        recipient: str,
        content: str,
        appointment_id: str | None = None,
        customer_id: str | None = None,
        scheduled_at: datetime | None = None,
        subject: str | None = None,
    ) -> Notification:
        notification = Notification(
            id=f"notif_{uuid.uuid4().hex[:12]}",
            tenant_id=tenant_id,
            appointment_id=appointment_id,
            customer_id=customer_id,
            notification_type=notification_type,
            channel=channel,
            recipient=recipient,
            content=content,
            status=NotificationStatus.PENDING,
            scheduled_at=scheduled_at or datetime.now(UTC),
        )
        self.session.add(notification)
        await self.session.flush()

        provider = self.providers.get(channel)
        if provider is None:
            notification.status = NotificationStatus.FAILED
            notification.error = f"No provider for channel '{channel}'"
        else:
            try:
                success = await provider.send(recipient, content, subject=subject)
                notification.status = NotificationStatus.SENT if success else NotificationStatus.FAILED
                if success:
                    notification.sent_at = datetime.now(UTC)
                else:
                    notification.error = f"{channel} provider is not configured"
            except Exception as e:  # noqa: BLE001 - record failure, never raise into caller
                logger.error(
                    "notification_send_failed",
                    channel=channel.value,
                    recipient=redact_pii(recipient),
                    error=redact_pii(str(e)),
                )
                notification.status = NotificationStatus.FAILED
                notification.error = str(e)

        await self.session.commit()
        return notification

    async def send_appointment_confirmation(self, appointment: Appointment, customer_email: str | None = None):
        content = (
            f"Your appointment is confirmed for "
            f"{appointment.start_time.strftime('%A, %B %d at %I:%M %p')}. "
            f"Appointment ID: {appointment.id}"
        )
        if customer_email:
            await self.send_notification(
                tenant_id=appointment.tenant_id,
                notification_type="appointment_created",
                channel=NotificationChannel.EMAIL,
                recipient=customer_email,
                content=content,
                appointment_id=appointment.id,
                customer_id=appointment.customer_id,
                subject="Your appointment is confirmed",
            )

    async def send_appointment_reminder(self, appointment: Appointment, customer_email: str | None = None):
        content = (
            f"Reminder: You have an appointment on "
            f"{appointment.start_time.strftime('%A, %B %d at %I:%M %p')}. "
            f"Appointment ID: {appointment.id}"
        )
        if customer_email:
            await self.send_notification(
                tenant_id=appointment.tenant_id,
                notification_type="appointment_reminder",
                channel=NotificationChannel.EMAIL,
                recipient=customer_email,
                content=content,
                appointment_id=appointment.id,
                customer_id=appointment.customer_id,
                subject="Appointment reminder",
            )

    async def send_cancellation_notice(self, appointment: Appointment, customer_email: str | None = None):
        content = (
            f"Your appointment on "
            f"{appointment.start_time.strftime('%A, %B %d at %I:%M %p')} has been cancelled. "
            f"Appointment ID: {appointment.id}"
        )
        if customer_email:
            await self.send_notification(
                tenant_id=appointment.tenant_id,
                notification_type="appointment_cancelled",
                channel=NotificationChannel.EMAIL,
                recipient=customer_email,
                content=content,
                appointment_id=appointment.id,
                customer_id=appointment.customer_id,
                subject="Your appointment has been cancelled",
            )


async def notify_safely(session, method: str, appointment: Appointment, customer_email: str | None) -> None:
    """Send an appointment notice after the change is committed.

    The appointment is already saved, so a failure here is logged and never
    reported to the customer as a failed booking or cancellation.
    """
    try:
        await getattr(NotificationService(session), method)(appointment, customer_email)
    except Exception:
        await session.rollback()
        logger.exception("appointment_notification_failed", method=method)
