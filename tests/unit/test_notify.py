"""Notification text, settings and the SES call shape (no AWS)."""

from __future__ import annotations

import asyncio
import uuid

import pytest
from pydantic import ValidationError

from aieos.core.settings import NotificationSettings
from aieos.gateway.notify import Claimed, clean, compose
from aieos.integrations.email import Email, SesTransport


def claimed(kind: str, **payload) -> Claimed:
    return Claimed(uuid.uuid4(), uuid.uuid4(), "Acme", kind, uuid.uuid4(), payload, 1, ["a@x.test"])


def test_clean_removes_line_breaks_and_bounds_length():
    assert clean("a\r\nBcc: b@evil\x00c") == "a Bcc: b@evil c"
    assert len(clean("x" * 500, 50)) == 50


def test_messages_without_a_public_url_have_no_link():
    mail = compose(claimed("budget_warning", spent_usd="0.8", budget_usd="1", workflow_title="T"), "a@x.test", None)
    assert "http" not in mail.body and "0.80 USD de 1.00 USD" in mail.body


def test_bad_amounts_do_not_break_the_message():
    mail = compose(claimed("budget_exhausted", spent_usd="oops"), "a@x.test", None)
    assert "? de ?" in mail.body and "sin título" in mail.subject


@pytest.mark.parametrize(
    "env",
    [
        {"notify_backend": "ses"},  # no sender
        {"notify_backend": "ses", "notify_from": "not-an-address"},
        {"notify_backend": "log", "public_url": "http://example.com"},  # links must be https
    ],
)
def test_settings_refuse_unsafe_or_incomplete_config(env):
    with pytest.raises(ValidationError):
        NotificationSettings(_env_file=None, **env)


def test_settings_defaults_are_off():
    assert NotificationSettings(_env_file=None).notify_backend == "none"


def test_ses_transport_sends_plain_text_to_one_recipient():
    calls = []

    class Client:
        def send_email(self, **kw):
            calls.append(kw)

    asyncio.run(SesTransport("noreply@x.test", client=Client()).send(Email("a@x.test", "S", "B")))
    (kw,) = calls
    assert kw["FromEmailAddress"] == "noreply@x.test" and kw["Destination"] == {"ToAddresses": ["a@x.test"]}
    assert set(kw["Content"]["Simple"]["Body"]) == {"Text"}  # no HTML
