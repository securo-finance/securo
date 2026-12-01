"""The branded HTML part every email carries beside its plain text (#2119).

One layout for every message the instance sends: the logo at the top, a
white card on a light gray page, the actionable link as an indigo button
with the plain address under it, and the app's name in a small footer. The
plain text part is untouched, so a client that shows no HTML still reads
the same message.

The document is table-based with inline styles because Gmail drops most of
a <style> block and Outlook has no flexbox; the one rule kept there is the
button's hover colour, which is decoration only.

Nothing here reads a setting or the network: the caller hands in the text,
the app name, the instance address and the language.
"""

import html
import re

# The button's label, per template language (see `template_language`).
BUTTON_LABELS = {"en": "Open the link", "pt": "Abrir o link"}

# An address alone on its line is the one the reader is meant to open, and it
# becomes the button. Anywhere else the text keeps its own words.
LINK_LINE = re.compile(r"https?://\S+")

PAGE_BACKGROUND = "#F4F4F7"
CARD_BACKGROUND = "#FFFFFF"
INK = "#1F2937"
MUTED = "#6B7280"
BUTTON_BACKGROUND = "#6366F1"
BUTTON_HOVER_BACKGROUND = "#4F46E5"
FONT = (
    "'DM Sans', system-ui, -apple-system, 'Segoe UI', Roboto, Helvetica,"
    " Arial, sans-serif"
)


def logo_url(frontend_url: str) -> str:
    """Where the instance serves the PNG logo.

    A PNG and not the SVG the app uses elsewhere: Gmail and Outlook show no
    SVG at all, so the header would be empty where most readers look.
    """
    return f"{frontend_url.rstrip('/')}/email-logo.png"


def _paragraph(lines: list[str]) -> str:
    """One block of the body, escaped: the admin's text is never markup."""
    body = "<br>".join(html.escape(line) for line in lines)
    return (
        f'<p style="margin: 0 0 16px; font-size: 15px; line-height: 24px;'
        f' color: {INK}; font-family: {FONT};">{body}</p>'
    )


def _button(url: str, language: str) -> str:
    """The link as a button, with the plain address under it.

    The address is repeated on purpose: a button that a client renders flat
    or strips still leaves something to click, and the reader can check where
    it leads before opening it.
    """
    label = BUTTON_LABELS.get(language[:2], BUTTON_LABELS["en"])
    href = html.escape(url, quote=True)
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0" border="0"'
        ' style="margin: 24px 0 8px;"><tr><td>'
        f'<a class="securo-button" href="{href}"'
        ' style="display: inline-block; padding: 14px 28px; border-radius: 8px;'
        f" background-color: {BUTTON_BACKGROUND}; color: #FFFFFF;"
        ' font-size: 16px; font-weight: 600; text-decoration: none;'
        f' font-family: {FONT};">{label}</a>'
        "</td></tr></table>"
        '<p style="margin: 0 0 24px; font-size: 13px; line-height: 20px;'
        f' color: {MUTED}; font-family: {FONT}; word-break: break-all;">'
        f"{html.escape(url)}</p>"
    )


def _body(text: str, language: str) -> str:
    """The plain text as HTML: blank lines split paragraphs, a line that is
    only an address becomes the button."""
    parts: list[str] = []
    paragraph: list[str] = []

    def flush() -> None:
        if paragraph:
            parts.append(_paragraph(paragraph))
            paragraph.clear()

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            flush()
        elif LINK_LINE.fullmatch(stripped):
            flush()
            parts.append(_button(stripped, language))
        else:
            paragraph.append(stripped)
    flush()
    return "".join(parts)


def render(text: str, *, app_name: str, frontend_url: str, language: str = "en") -> str:
    """Wrap a plain text body into the HTML document that carries it."""
    brand = html.escape(app_name)
    logo = html.escape(logo_url(frontend_url), quote=True)
    tag = html.escape(language, quote=True)
    return (
        "<!DOCTYPE html>\n"
        f'<html lang="{tag}">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{brand}</title>\n"
        "<style>\n"
        f".securo-button:hover {{ background-color: {BUTTON_HOVER_BACKGROUND} !important; }}\n"
        "</style>\n"
        "</head>\n"
        f'<body style="margin: 0; padding: 0; background-color: {PAGE_BACKGROUND};">\n'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0"'
        f' border="0" style="background-color: {PAGE_BACKGROUND};">\n'
        '<tr><td align="center" style="padding: 32px 16px;">\n'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0"'
        ' border="0" style="max-width: 560px; margin: 0 auto;'
        f' background-color: {CARD_BACKGROUND}; border-radius: 12px;">\n'
        '<tr><td align="center" style="padding: 32px 32px 8px;">\n'
        f'<img src="{logo}" width="48" height="48" alt="{brand}"'
        ' style="display: block; width: 48px; height: 48px; border: 0;">\n'
        "</td></tr>\n"
        '<tr><td style="padding: 8px 32px 32px;">\n'
        f"{_body(text, language)}\n"
        "</td></tr>\n"
        "</table>\n"
        '<p style="margin: 16px 0 0; font-size: 12px; line-height: 18px;'
        f' color: {MUTED}; font-family: {FONT};">{brand}</p>\n'
        "</td></tr>\n"
        "</table>\n"
        "</body>\n"
        "</html>\n"
    )
