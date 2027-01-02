"""The HTML part of every email the app sends (ADR 0117).

Drawn from the finished plain text, so the two parts always say the same thing
and there is one place where text becomes markup. Everything is escaped: the
only markup in a message is the layout below, whatever an admin typed.

Mail clients read an old, uneven subset of HTML, hence the tables and the
inline styles. The one rule in `<style>` is the button's hover, which cannot be
inline; a client that drops it loses nothing else. The web font is named, never
loaded: a font request would tell a third party the message was opened.
"""

from html import escape

_FONT = "font-family:'DM Sans',system-ui,-apple-system,'Segoe UI',Roboto,Arial,sans-serif"
_BUTTON_COLOR = "#6366F1"
_BUTTON_HOVER_COLOR = "#4F46E5"


def _paragraph(lines: list[str]) -> str:
    text = "<br>".join(escape(line) for line in lines)
    return f'<p style="margin:0 0 16px;{_FONT};font-size:16px;line-height:24px;color:#374151">{text}</p>'


def _button(link: str, label: str) -> str:
    """The button, and the address under it for whoever cannot use one."""
    href = escape(link)
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin:8px 0 16px"><tr>'
        # Outlook ignores the padding of a link, so there the cell carries it.
        f'<td bgcolor="{_BUTTON_COLOR}" style="border-radius:8px;mso-padding-alt:12px 24px">'
        f'<a class="button" href="{href}" style="display:inline-block;padding:12px 24px;'
        f"background-color:{_BUTTON_COLOR};border-radius:8px;{_FONT};font-size:16px;line-height:24px;"
        f'font-weight:600;color:#ffffff;text-decoration:none">{escape(label)}</a></td></tr></table>'
        f'<p style="margin:0 0 24px;{_FONT};font-size:13px;line-height:20px;word-break:break-all">'
        f'<a href="{href}" style="color:#6b7280;text-decoration:underline">{href}</a></p>'
    )


def _content(text: str, link: str | None, button: str) -> str:
    """The text as paragraphs, a blank line between two, with the line that is
    exactly the link drawn as the button."""
    blocks: list[str] = []
    paragraph: list[str] = []

    def close_paragraph() -> None:
        if paragraph:
            blocks.append(_paragraph(paragraph))
            paragraph.clear()

    for line in map(str.strip, text.splitlines()):
        if link and line == link:
            close_paragraph()
            blocks.append(_button(link, button))
        elif line:
            paragraph.append(line)
        else:
            close_paragraph()
    close_paragraph()
    return "".join(blocks)


def render_html(
    text: str,
    *,
    app_name: str,
    logo_url: str,
    language: str,
    link: str | None = None,
    button: str = "",
) -> str:
    """The HTML part for a finished plain text message.

    `link` is the address the text carries alone on a line, and `button` what
    its button says. The logo is an address on the instance: nothing is fetched
    here, and a client that blocks images shows the instance's name instead.
    """
    name = escape(app_name)
    return (
        f'<!DOCTYPE html><html lang="{escape(language)}"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="color-scheme" content="light"><meta name="supported-color-schemes" content="light">'
        f"<title>{name}</title>"
        f"<style>a.button:hover{{background-color:{_BUTTON_HOVER_COLOR}!important}}</style></head>"
        '<body style="margin:0;padding:0;background-color:#f3f4f6">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="#f3f4f6">'
        '<tr><td align="center" style="padding:32px 16px">'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="max-width:560px">'
        '<tr><td align="center" style="padding:0 0 24px">'
        f'<img src="{escape(logo_url)}" width="48" height="48" alt="{name}" '
        f'style="display:block;border:0;{_FONT};font-size:16px;font-weight:600;color:#374151"></td></tr>'
        '<tr><td bgcolor="#ffffff" style="padding:32px 32px 16px;border:1px solid #e5e7eb;border-radius:12px">'
        f"{_content(text, link, button)}</td></tr>"
        f'<tr><td align="center" style="padding:24px 0 0;{_FONT};font-size:13px;line-height:20px;color:#6b7280">'
        f"{name}</td></tr></table></td></tr></table></body></html>"
    )
