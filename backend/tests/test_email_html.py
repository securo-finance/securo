"""The branded HTML part every message carries beside its plain text (#2119).

What is checked is the document itself, the escaping that keeps an admin's
text from becoming markup, and that both providers carry the two parts: the
relay as alternatives, the API as the text and html fields.
"""

import json
from email.message import EmailMessage

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import get_settings
from app.services import email_layout, email_service


@pytest.fixture
def email_on():
    """The switch on, with a relay and an API key configured."""
    settings = get_settings()
    previous = (
        settings.email_enabled,
        settings.email_provider,
        settings.frontend_url,
        settings.smtp_host,
        settings.smtp_security,
        settings.email_from,
        settings.password_reset_token_minutes,
        settings.resend_api_key,
        settings.resend_api_url,
    )
    settings.email_enabled = True
    settings.email_provider = "smtp"
    settings.frontend_url = "https://app.example.com"
    settings.smtp_host = "smtp.example.com"
    settings.smtp_security = "starttls"
    settings.email_from = "Securo <no-reply@example.com>"
    settings.password_reset_token_minutes = 60
    settings.resend_api_key = SecretStr("test-key")
    settings.resend_api_url = "https://api.resend.example"
    yield settings
    (
        settings.email_enabled,
        settings.email_provider,
        settings.frontend_url,
        settings.smtp_host,
        settings.smtp_security,
        settings.email_from,
        settings.password_reset_token_minutes,
        settings.resend_api_key,
        settings.resend_api_url,
    ) = previous


class _Relay:
    """A relay that keeps the message instead of sending it."""

    instances: list["_Relay"] = []

    def __init__(self, host, port, timeout=None, context=None):
        self.host = host
        self.port = port
        self.messages: list[EmailMessage] = []
        self.started_tls = False
        self.logged_in = False
        self.quit_called = False
        _Relay.instances.append(self)

    def starttls(self, context=None):
        self.started_tls = True

    def login(self, username, password):
        self.logged_in = True

    def send_message(self, message):
        self.messages.append(message)

    def quit(self):
        self.quit_called = True

    def close(self):
        pass


@pytest.fixture
def relay(monkeypatch, email_on):
    """The relay replaced, so the composed message can be read."""
    _Relay.instances.clear()
    monkeypatch.setattr(email_service.smtplib, "SMTP", _Relay)
    monkeypatch.setattr(email_service.smtplib, "SMTP_SSL", _Relay)
    return _Relay.instances


def _api_calls(monkeypatch):
    """Point the API provider at a fake endpoint instead of the network."""
    calls: list[httpx.Request] = []

    def _handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"id": "abc"})

    monkeypatch.setattr(
        email_service,
        "_httpx_client",
        lambda timeout: httpx.AsyncClient(
            transport=httpx.MockTransport(_handle), timeout=timeout
        ),
    )
    return calls


LINK = "https://app.example.com/reset-password?token=abc"


def _message(text: str = f"Open the link.\n\n{LINK}\n", language: str = "en"):
    return email_service.Email(
        to="ana@example.com",
        subject="Reset your password",
        text=text,
        language=language,
    )


# The two parts leaving the instance


@pytest.mark.asyncio
async def test_the_api_provider_carries_the_text_and_the_html(monkeypatch, email_on):
    email_on.email_provider = "resend"
    calls = _api_calls(monkeypatch)

    await email_service.send_email(_message())

    payload = json.loads(calls[0].content)
    assert payload["text"] == _message().text
    assert payload["html"].startswith("<!DOCTYPE html>")
    assert "Open the link." in payload["html"]


@pytest.mark.asyncio
async def test_the_relay_sends_the_two_parts_as_alternatives(relay, email_on):
    await email_service.send_email(_message())

    sent = relay[-1].messages
    assert len(sent) == 1
    message = sent[0]
    assert message.get_content_type() == "multipart/alternative"
    assert [part.get_content_type() for part in message.iter_parts()] == [
        "text/plain",
        "text/html",
    ]


@pytest.mark.asyncio
async def test_the_plain_text_part_is_the_message_unchanged(relay, email_on):
    await email_service.send_email(_message())

    plain = relay[-1].messages[0].get_body(("plain",)).get_content()
    assert plain.strip() == _message().text.strip()


# The layout itself


def test_the_logo_comes_from_the_instance():
    document = email_layout.render(
        "Hello.", app_name="Securo", frontend_url="https://app.example.com"
    )
    assert 'src="https://app.example.com/email-logo.png"' in document


def test_the_logo_url_drops_a_trailing_slash():
    assert (
        email_layout.logo_url("https://app.example.com/")
        == "https://app.example.com/email-logo.png"
    )


def test_the_link_line_becomes_a_button_with_the_plain_address_under_it():
    document = email_layout.render(
        f"Open:\n\n{LINK}\n\nSee you.", app_name="Securo", frontend_url="https://app.example.com"
    )
    assert '<a class="securo-button" href="https://app.example.com/reset-password?token=abc"' in document
    assert document.count(LINK) == 2


def test_the_button_label_follows_the_language():
    pt = email_layout.render(
        f"Abra:\n\n{LINK}", app_name="Securo", frontend_url="https://app.example.com", language="pt"
    )
    en = email_layout.render(
        f"Open:\n\n{LINK}", app_name="Securo", frontend_url="https://app.example.com", language="en"
    )
    assert ">Abrir o link</a>" in pt
    assert ">Open the link</a>" in en


def test_a_link_inside_a_sentence_stays_text():
    document = email_layout.render(
        f"Open {LINK} to continue.", app_name="Securo", frontend_url="https://app.example.com"
    )
    # The class also names the hover rule in <style>, so look for the anchor.
    assert 'class="securo-button"' not in document
    assert LINK in document


def test_text_that_looks_like_markup_is_shown_not_run():
    document = email_layout.render(
        'Hi <script>alert("x")</script>', app_name="Securo", frontend_url="https://app.example.com"
    )
    assert "<script>" not in document
    assert "&lt;script&gt;" in document


def test_an_anchor_written_by_the_admin_never_becomes_one():
    document = email_layout.render(
        '<a href="https://evil.example">Click</a>',
        app_name="Securo",
        frontend_url="https://app.example.com",
    )
    assert "<a " not in document
    assert "&lt;a href=&quot;https://evil.example&quot;&gt;" in document


def test_the_app_name_is_escaped_in_the_footer_and_the_title():
    document = email_layout.render(
        "Hi.", app_name="A & B", frontend_url="https://app.example.com"
    )
    assert "<title>A &amp; B</title>" in document
    assert ">A &amp; B</p>" in document


def test_the_button_keeps_its_hover_colour():
    document = email_layout.render(
        f"{LINK}", app_name="Securo", frontend_url="https://app.example.com"
    )
    assert "#6366F1" in document
    assert ".securo-button:hover { background-color: #4F46E5 !important; }" in document


def test_a_body_without_a_link_gets_no_button():
    document = email_layout.render(
        "Nothing to open.", app_name="Securo", frontend_url="https://app.example.com"
    )
    assert 'class="securo-button"' not in document
    assert "Nothing to open." in document


# The language the message was written in


def test_the_recovery_message_keeps_its_language_for_the_layout():
    message = email_service.password_reset_email(
        "ana@example.com", LINK, "pt-BR", 60
    )
    assert message.language == "pt"
    assert ">Abrir o link</a>" in email_layout.render(
        message.text,
        app_name="Securo",
        frontend_url="https://app.example.com",
        language=message.language,
    )


def test_the_first_access_message_keeps_its_language_for_the_layout():
    message = email_service.first_access_email(
        "ana@example.com", LINK, "pt-BR", 72 * 60
    )
    assert message.language == "pt"


def test_a_language_the_messages_are_not_written_in_falls_back_to_english():
    message = email_service.password_reset_email("ana@example.com", LINK, None, 60)
    assert message.language == "en"
