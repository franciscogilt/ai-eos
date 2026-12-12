"""Delivers the notification outbox (migration 0009) by email.

Runs in the gateway worker. It reads across tenants only through `app_claim_notifications` and
`app_finish_notification`. Each claim is a 5-minute lease, so two workers never send the same row,
and a crashed sender's rows are picked up again. Failures are retried with backoff up to
`notify_max_attempts`, then left marked as failed.

The text is plain and built only from platform facts: the workflow title someone typed, a tool name,
amounts and links. Agent-written text (such as an approval summary) is never put in an email,
so a model cannot send messages to people through it.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from aieos.core.logging import get_logger
from aieos.integrations.email import Email, EmailTransport
from aieos.persistence.db import Database

log = get_logger(__name__)

# Sending: SES/AWS errors and network failures. Anything else is a bug and stops the loop loudly.
_SEND_ERRORS = (ClientError, BotoCoreError, OSError)

_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")


@dataclass(frozen=True)
class Claimed:
    id: UUID
    org_id: UUID
    org_name: str
    kind: str
    workflow_id: UUID | None
    payload: dict[str, Any]
    attempts: int
    recipients: list[str]


def clean(value: Any, limit: int = 120) -> str:
    """One line, no control characters (no header injection), bounded length."""
    one_line = " ".join(_CONTROL.sub(" ", str(value or "")).split())
    return one_line if len(one_line) <= limit else one_line[: limit - 1] + "…"


def _money(value: Any) -> str:
    try:
        return f"{Decimal(str(value)):.2f} USD"
    except (InvalidOperation, ValueError):
        return "?"


def compose(n: Claimed, to: str, public_url: str | None) -> Email:
    title = clean(n.payload.get("workflow_title") or "sin título", 100)
    org = clean(n.org_name, 80)
    link = f"{public_url.rstrip('/')}/ui/#/w/{n.workflow_id}" if public_url and n.workflow_id else None
    if n.kind == "approval_requested":
        subject = f"[AI-EOS] Aprobación pendiente: {title}"
        lines = [
            f'El flujo "{title}" de {org} espera una aprobación para {clean(n.payload.get("tool"), 60)} '
            f"(nivel {clean(n.payload.get('level'), 4)}).",
            "Hasta que alguien la apruebe o la rechace, el flujo no avanza.",
        ]
        why = "porque puedes aprobar en"
    elif n.kind == "budget_warning":
        subject = f"[AI-EOS] 80% del presupuesto: {title}"
        lines = [
            f'El flujo "{title}" de {org} usó {_money(n.payload.get("spent_usd"))} '
            f"de {_money(n.payload.get('budget_usd'))}.",
        ]
        why = "porque administras"
    else:
        subject = f"[AI-EOS] Presupuesto agotado: {title}"
        lines = [
            f'El flujo "{title}" de {org} agotó su presupuesto: {_money(n.payload.get("spent_usd"))} '
            f"de {_money(n.payload.get('budget_usd'))}.",
            "Los agentes no harán más llamadas a modelos en este flujo.",
        ]
        why = "porque administras"
    body = "\n".join(
        [
            "Hola,",
            "",
            *lines,
            *([f"Ábrelo en el panel: {link}"] if link else []),
            "",
            f"Recibes este correo {why} {org} en AI-EOS.",
        ]
    )
    return Email(to=to, subject=clean(subject, 150), body=body)


class NotificationSender:
    def __init__(
        self,
        db: Database,
        transport: EmailTransport,
        *,
        public_url: str | None,
        max_attempts: int = 5,
        batch: int = 20,
    ) -> None:
        self._db = db
        self._transport = transport
        self._public_url = public_url
        self._max_attempts = max_attempts
        self._batch = batch

    async def _claim(self) -> list[Claimed]:
        async with self._db.engine.begin() as conn:
            rows = (await conn.execute(text("SELECT * FROM app_claim_notifications(:n)"), {"n": self._batch})).all()
        return [
            Claimed(r.id, r.org_id, r.org_name, r.kind, r.workflow_id, dict(r.payload), r.attempts, list(r.recipients))
            for r in rows
        ]

    async def _finish(self, notification_id: UUID, error: str | None, final: bool) -> None:
        async with self._db.engine.begin() as conn:
            await conn.execute(
                text("SELECT app_finish_notification(:id, :err, :final)"),
                {"id": notification_id, "err": error, "final": final},
            )

    async def run_once(self) -> int:
        """Send one batch; returns how many notifications were handled."""
        claimed = await self._claim()
        for n in claimed:
            if not n.recipients:
                await self._finish(n.id, "no recipients with an email for this kind", True)
                continue
            try:
                for to in n.recipients:
                    await self._transport.send(compose(n, to, self._public_url))
            except _SEND_ERRORS as exc:  # retried with backoff, then recorded as failed
                final = n.attempts >= self._max_attempts
                await self._finish(n.id, f"{type(exc).__name__}: {exc}", final)
                log.warning("notification.failed", id=str(n.id), attempts=n.attempts, final=final)
                continue
            await self._finish(n.id, None, False)
            log.info("notification.sent", id=str(n.id), kind=n.kind, recipients=len(n.recipients))
        return len(claimed)

    async def run_forever(self, *, interval_seconds: float = 30) -> None:
        while True:
            try:
                handled = await self.run_once()
            except (SQLAlchemyError, OSError):  # the loop survives a database hiccup
                log.exception("notification.loop_error")
                handled = 0
            if handled < self._batch:
                await asyncio.sleep(interval_seconds)
