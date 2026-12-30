"""Single sign-on that ends in a native app instead of the web page (ADR 0108).

The browser cannot hand a session to an app safely: another app may claim the
same address. It hands over a one-time code instead, and only the app that
started the sign-in holds the verifier that redeems it (PKCE, RFC 7636).
"""

import base64
import hashlib
import hmac
import json
import re
import secrets
import uuid
from urllib.parse import urlencode

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_jwt_strategy
from app.core.config import get_settings
from app.core.redis import get_redis
from app.models.user import User

# Long enough for the browser to ask "open in the app?" and the app to start.
APP_CODE_TTL = 120

_S256_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")


def allowed_redirect_uris() -> list[str]:
    raw = get_settings().oidc_app_redirect_uris
    return [uri.strip() for uri in raw.split(",") if uri.strip()]


def app_return(redirect_uri: str | None, code_challenge: str | None) -> dict[str, str] | None:
    """What to keep with the sign-in so it ends in the app; None for the web.

    ValueError when the address is not allowed or the challenge is not an S256
    one: falling back to the web page would leave the app waiting.
    """
    if redirect_uri is None and code_challenge is None:
        return None
    if redirect_uri is None or redirect_uri not in allowed_redirect_uris():
        raise ValueError("app_redirect_uri is not an allowed app address")
    if code_challenge is None or not _S256_CHALLENGE.fullmatch(code_challenge):
        raise ValueError("app_code_challenge must be an S256 code challenge")
    return {"redirect_uri": redirect_uri, "code_challenge": code_challenge}


def return_url(redirect_uri: str, **params: str) -> str:
    separator = "&" if "?" in redirect_uri else "?"
    return f"{redirect_uri}{separator}{urlencode(params)}"


async def issue_code(user: User, code_challenge: str) -> str:
    code = secrets.token_urlsafe(32)
    redis = await get_redis()
    await redis.set(
        f"oidc_app_code:{code}",
        json.dumps({"user_id": str(user.id), "code_challenge": code_challenge}),
        ex=APP_CODE_TTL,
    )
    return code


async def redeem_code(session: AsyncSession, code: str, code_verifier: str) -> str | None:
    """The session token the code stands for, or None. Any try spends the code."""
    redis = await get_redis()
    raw = await redis.getdel(f"oidc_app_code:{code}")
    if raw is None:
        return None
    data = json.loads(raw)
    digest = hashlib.sha256(code_verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    if not hmac.compare_digest(challenge, data["code_challenge"]):
        return None
    user = await session.get(User, uuid.UUID(data["user_id"]))
    if user is None or not user.is_active:
        return None
    return await get_jwt_strategy().write_token(user)
