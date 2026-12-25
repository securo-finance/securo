# 0117. Every email carries an HTML part, drawn from its plain text

- Status: Accepted
- Date: 2026-12-25
- Origin: #2119
- Extends: [0044](0044-email-password-recovery.md), [0046](0046-email-provider-and-templates.md), [0062](0062-workspace-invitations.md)

## Context

Every message went out as plain text only. A branded message is easier to recognize and to act on, but the text can come from an admin's template (ADR 0046), and the message leads into an account: the HTML must not give that text a way to add markup or a second place to click.

## Decision

- **One layout.** `render_html` in `backend/app/services/email_layout.py` draws the HTML of the recovery, first-access and invitation messages. The notification email channel does not exist yet (ADR 0041); when it does, it uses the same function, which also takes a message with no link.
- **The HTML comes from the finished text.** `render_html` receives the text part with its placeholders filled in, so the two parts cannot say different things. The templates stay plain text, and the text part is unchanged.
- **Everything is escaped.** The text, the instance's name, the link and the logo address are all escaped. The line that is exactly the message's link becomes the button, with the address under it; ADR 0046 already makes that line unique. The button's label is in the code, in English and Portuguese, not in the template.
- **Both providers send both parts.** Resend gets `text` and `html`; over SMTP the message is a multipart alternative, text first.
- **No new outbound call** (ADR 0016). The logo is `frontend/public/email-logo.png`, which the instance serves under `FRONTEND_URL`, and sending fetches nothing. The layout names DM Sans without loading it.

## Consequences

- The reader's mail client may ask the instance for the logo. An instance the client cannot reach shows its name there instead.
- An admin cannot style a message or change the button's label from the template; either one is a code change.
- The layout is light only. Tables and inline styles stay, because mail clients need them.

## Enforced by

`backend/tests/test_email_html.py`: the Resend payload and the SMTP message carry both parts; every message has the logo, one button and the address under it; markup in an admin's body, the instance's name or the link comes out escaped; the text part is unchanged.
