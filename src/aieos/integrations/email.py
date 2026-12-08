"""Email transports for notifications. Plain text only; one message per recipient (no shared To list)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from aieos.core.logging import get_logger

log = get_logger(__name__)


@dataclass(frozen=True)
class Email:
    to: str
    subject: str
    body: str


class EmailTransport(Protocol):
    async def send(self, email: Email) -> None: ...


class LogTransport:
    """Local development: the message goes to the log instead of a mailbox."""

    async def send(self, email: Email) -> None:
        log.info("email.logged", to=email.to, subject=email.subject, body=email.body)


class SesTransport:
    """Amazon SES (v2 API). Credentials come from the task role; no keys are configured here."""

    def __init__(self, sender: str, *, client: Any = None, region: str | None = None) -> None:
        if client is None:
            import boto3

            client = boto3.client("sesv2", region_name=region)
        self._client = client
        self._sender = sender

    async def send(self, email: Email) -> None:
        import asyncio

        await asyncio.to_thread(
            self._client.send_email,
            FromEmailAddress=self._sender,
            Destination={"ToAddresses": [email.to]},
            Content={
                "Simple": {
                    "Subject": {"Data": email.subject, "Charset": "UTF-8"},
                    "Body": {"Text": {"Data": email.body, "Charset": "UTF-8"}},
                }
            },
        )
