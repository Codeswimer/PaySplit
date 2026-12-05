from __future__ import annotations

from abc import ABC, abstractmethod

import httpx

from ..config import logger, settings

class EmailProvider(ABC):
    @abstractmethod
    async def send_email(self, to_email: str, subject: str, body: str) -> None:
        raise NotImplementedError


class ResendEmailAdapter(EmailProvider):
    """Sends through Resend when configured; otherwise writes to the log outbox."""

    async def send_email(self, to_email: str, subject: str, body: str) -> None:
        if settings.RESEND_API_KEY:
            try:
                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await client.post(
                        "https://api.resend.com/emails",
                        headers={"Authorization": f"Bearer {settings.RESEND_API_KEY}"},
                        json={"from": settings.EMAIL_FROM, "to": [to_email], "subject": subject, "text": body},
                    )
                if 200 <= resp.status_code < 300:
                    return
                logger.warning("Resend rejected email to %s: status=%s", to_email, resp.status_code)
            except httpx.HTTPError as exc:
                logger.warning("Resend email delivery failed: %s", exc)
        logger.info("[EMAIL OUTBOX] To=%s | Subject=%s | Body=%s", to_email, subject, body)


email_provider: EmailProvider = ResendEmailAdapter()
