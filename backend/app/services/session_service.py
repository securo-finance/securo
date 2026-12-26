"""What a person gets once their password is accepted: a session, or the 2FA step.

The sign-in route and the first-access link (#1967) both end here, so an
account with a second factor is asked for it whichever way it came in.
"""

import json
import secrets

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_jwt_strategy
from app.core.redis import get_redis
from app.models.passkey import UserPasskey
from app.models.user import User

TEMP_TOKEN_TTL = 300  # 5 minutes


async def issue_session(user: User, session: AsyncSession) -> dict:
    """A bearer token for the user, or the 2FA challenge when they enabled it."""
    available_methods = []
    if user.is_2fa_enabled and user.totp_secret:
        available_methods.append("totp")
        # A passkey doubles as a second factor only when the user explicitly
        # enabled 2FA. On its own it is a passwordless login alternative:
        # requiring it on top of the password would permanently lock the
        # account if the passkey is lost (there are no recovery codes).
        passkey_count = await session.scalar(
            select(func.count()).select_from(UserPasskey).where(UserPasskey.user_id == user.id)
        )
        if passkey_count and passkey_count > 0:
            available_methods.append("passkey")

    if available_methods:
        r = await get_redis()
        temp_token = secrets.token_urlsafe(32)
        await r.set(
            f"2fa_temp:{temp_token}",
            json.dumps({"user_id": str(user.id), "available_methods": available_methods}),
            ex=TEMP_TOKEN_TTL,
        )
        return {"requires_2fa": True, "temp_token": temp_token, "available_methods": available_methods}

    token = await get_jwt_strategy().write_token(user)
    return {"access_token": token, "token_type": "bearer"}
