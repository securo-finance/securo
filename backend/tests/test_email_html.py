"""The HTML part sent next to the plain text of every email (#2119, ADR 0117).

The text part is what was always sent. The HTML part is drawn from it, so what
is checked here is that both arrive, that nothing an admin typed becomes
markup, and that only the message's own link can be clicked.
"""

import json
import smtplib
from email.message import EmailMessage
from html.parser import HTMLParser

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import get_settings
from app.services import email_service
from app.services.email_layout import render_html

LINK = "https://app.example.com/reset-password?token=abc&lng=en"
LOGO = "https://app.example.com/email-logo.png"


class _Page(HTMLParser):
    """The tags, addresses and visible text a mail client would read."""

    def __init__(self, html: str | None):
        assert html is not None, "the message has no HTML part"
        super().__init__(convert_charrefs=True)
        self.language: str | None = None
        self.tags: list[str] = []
        self.hrefs: list[str | None] = []
        self.sources: list[str | None] = []
        self.links: list[str] = []
        self.text = ""
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        found = dict(attrs)
        if tag == "html":
            self.language = found.get("lang")
        if "href" in found:
            self.hrefs.append(found["href"])
        if "src" in found:
            self.sources.append(found["src"])
        if tag == "a":
            self.links.append("")

    def handle_data(self, data):
        self.text += data
        if self.links and self.tags[-1] == "a":
            self.links[-1] += data


@pytest.fixture(autouse=True)
def email_on(monkeypatch):
    settings = get_settings()
    for name, value in {
        "email_enabled": True,
        "email_provider": "smtp",
        "frontend_url": "https://app.example.com/",
        "smtp_host": "smtp.example.com",
        "smtp_username": "",
        "smtp_security": "none",
        "email_from": "Securo <no-reply@example.com>",
        "resend_api_key": SecretStr("test-key"),
        "resend_api_url": "https://api.resend.example",
    }.items():
        monkeypatch.setattr(settings, name, value)
    return settings


def _recovery(**kwargs) -> email_service.Email:
    return email_service.password_reset_email("ana@example.com", LINK, "en", 60, **kwargs)


MESSAGES = {
    "recovery": lambda language: email_service.password_reset_email(
        "ana@example.com", LINK, language, 60
    ),
    "first access": lambda language: email_service.first_access_email(
        "ana@example.com", LINK, language, 4320
    ),
    "invitation": lambda language: email_service.invitation_email(
        "ana@example.com", LINK, language, 7
    ),
}


# Both parts leave, through either provider


@pytest.mark.asyncio
async def test_the_api_payload_carries_both_parts(monkeypatch, email_on):
    email_on.email_provider = "resend"
    calls: list[httpx.Request] = []

    def _handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"id": "abc"})

    monkeypatch.setattr(
        email_service,
        "_httpx_client",
        lambda timeout: httpx.AsyncClient(transport=httpx.MockTransport(_handle)),
    )
    message = _recovery()

    await email_service.send_email(message)

    # One request, to the provider: the logo is not fetched.
    assert [str(call.url) for call in calls] == ["https://api.resend.example/emails"]
    payload = json.loads(calls[0].content)
    assert payload["text"] == message.text
    assert payload["html"] == message.html
    assert LOGO in payload["html"]


@pytest.mark.asyncio
async def test_the_relay_gets_a_multipart_alternative_with_the_text_first(monkeypatch):
    handed: list[EmailMessage] = []

    class _FakeSMTP:
        def __init__(self, *_args, **_kwargs):
            pass

        def send_message(self, message):
            handed.append(message)

        def quit(self):
            pass

    monkeypatch.setattr(smtplib, "SMTP", _FakeSMTP)
    message = _recovery()

    await email_service.send_email(message)

    assert handed[0].get_content_type() == "multipart/alternative"
    parts = list(handed[0].iter_parts())
    # A client shows the last part it can read, so the HTML comes second.
    assert [part.get_content_type() for part in parts] == ["text/plain", "text/html"]
    assert parts[0].get_content() == message.text
    assert parts[1].get_content().strip() == message.html


# Every message uses the one layout, and its text part is unchanged


@pytest.mark.parametrize("language", ["en", "pt"])
@pytest.mark.parametrize("name", MESSAGES)
def test_every_message_has_the_logo_a_button_and_the_address_under_it(name, language):
    message = MESSAGES[name](language)
    page = _Page(message.html)

    assert page.sources == [LOGO]
    # The button and the plain address: the only two places to click.
    assert page.hrefs == [LINK, LINK]
    button, address = page.links
    assert button.strip() and LINK not in button
    assert address == LINK
    assert page.language == language
    # Everything the text part says is in the HTML part too.
    for line in message.text.splitlines():
        assert line.strip() in page.text


def test_the_text_part_is_what_was_always_sent():
    assert _recovery().text == (
        "Hi,\n\n"
        "We received a request to reset the password for your Securo account.\n"
        "Open the link below to choose a new password. It is valid for 60 minutes:\n\n"
        f"{LINK}\n\n"
        "If you did not ask for this, ignore this message: your password stays the same.\n"
    )


# Text can never become markup


def test_an_admin_body_with_markup_comes_out_escaped():
    body = (
        "<script>alert(1)</script>\n"
        '<a href="/elsewhere">Click here</a>\n'
        "<img src=x onerror=alert(1)> Tom & Jerry &lt;b&gt;\n\n"
        "{link}\n\n"
        "</td></table><style>*{{display:none}}</style>"
    )
    templates = email_service.validate_templates({"en": {"subject": "Reset", "body": body}})

    message = _recovery(templates=templates)
    page = _Page(message.html)

    assert "script" not in page.tags
    assert page.tags.count("style") == _Page(_recovery().html).tags.count("style")
    assert page.sources == [LOGO]
    assert page.hrefs == [LINK, LINK]
    # The reader sees what the admin typed, character by character.
    for line in message.text.splitlines():
        assert line.strip() in page.text


def test_the_instance_name_and_the_link_cannot_break_out_of_an_attribute():
    name = '"><script>alert(1)</script>'
    link = 'https://app.example.com/x?a="><b>&c=1'

    page = _Page(
        render_html(
            f"Hi\n\n{link}\n",
            app_name=name,
            logo_url=LOGO,
            language="en",
            link=link,
            button="Open",
        )
    )

    assert "script" not in page.tags
    assert "b" not in page.tags
    assert page.hrefs == [link, link]


def test_another_address_alone_on_its_line_stays_text():
    other = "https://elsewhere.example.com/help"

    page = _Page(
        render_html(
            f"Hi\n\n{other}\n\n{LINK}\n\n{other}\n",
            app_name="Securo",
            logo_url=LOGO,
            language="en",
            link=LINK,
            button="Open",
        )
    )

    assert page.hrefs == [LINK, LINK]
    assert page.text.count(other) == 2


# The layout by itself, for a message with nothing to open


def test_a_message_without_a_link_has_no_button():
    page = _Page(
        render_html("One line.\nAnother.\n\nThe end.", app_name="Securo", logo_url=LOGO, language="en")
    )

    assert page.hrefs == []
    assert "a" not in page.tags
    assert "One line." in page.text and "The end." in page.text


@pytest.mark.asyncio
async def test_a_message_with_only_text_still_goes_out_as_plain_text(monkeypatch):
    handed: list[EmailMessage] = []

    class _FakeSMTP:
        def __init__(self, *_args, **_kwargs):
            pass

        def send_message(self, message):
            handed.append(message)

        def quit(self):
            pass

    monkeypatch.setattr(smtplib, "SMTP", _FakeSMTP)

    await email_service.send_email(email_service.Email(to="a@example.com", subject="s", text="t"))

    assert handed[0].get_content_type() == "text/plain"
