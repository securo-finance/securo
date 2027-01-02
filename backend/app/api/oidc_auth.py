import asyncio
import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from datetime import datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
import jwt
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import RedirectResponse
from fastapi_users import schemas
from fastapi_users.exceptions import UserAlreadyExists
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import UserManager, get_jwt_strategy, get_user_manager
from app.core.config import get_settings
from app.core.database import get_async_session
from app.core.rate_limit import login_rate_limit
from app.core.redis import get_redis
from app.models.account import Account
from app.models.user import User
from app.models.workspace import WORKSPACE_ROLES, Workspace, WorkspaceMember
from app.services import account_lookup_service, admin_service, oidc_app_service
from app.services.category_service import create_default_categories
from app.services.rule_service import create_default_rules
from app.services.workspace_service import create_personal_workspace_for_user

router = APIRouter(prefix="/api/auth/oidc", tags=["auth"])
OIDC_STATE_TTL = 600

logger = logging.getLogger(__name__)


class OIDCConfigResponse(BaseModel):
    enabled: bool
    provider_name: str = "OIDC"
    local_auth_enabled: bool = True
    # Recovery by email exists only with EMAIL_ENABLED; the sign-in page reads
    # it here, next to the other sign-in options.
    password_reset_enabled: bool = False
    # Addresses a native app may return to: an app offers this sign-in only
    # when its own is listed.
    app_redirect_uris: list[str] = []


class InvalidProviderAnswer(HTTPException):
    """The provider's own answer is missing or wrong, whoever is signing in.

    The web answers it like any other 400. An app is told that the provider
    failed, not that the account was refused (`_app_error`).
    """


class OIDCAppTokenRequest(BaseModel):
    code: str = Field(min_length=1, max_length=128)
    # RFC 7636, section 4.1.
    code_verifier: str = Field(pattern=r"^[A-Za-z0-9._~-]{43,128}$")


class OIDCAppTokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class OIDCLogoutUrlResponse(BaseModel):
    # Where the browser goes after the local sign-out so the provider's own
    # session ends too (#1623); empty when there is nowhere to send it.
    logout_url: str = ""


async def _discover() -> dict[str, Any]:
    settings = get_settings()
    if not settings.oidc_enabled:
        raise HTTPException(status_code=404, detail="OIDC login is not enabled")
    if not settings.oidc_discovery_url:
        raise HTTPException(status_code=500, detail="OIDC_DISCOVERY_URL is required")
    async with httpx.AsyncClient(timeout=10) as client:
        response = await client.get(settings.oidc_discovery_url)
        response.raise_for_status()
        return response.json()


def _redirect_uri() -> str:
    settings = get_settings()
    return settings.oidc_redirect_uri or f"{settings.frontend_url.rstrip('/')}/api/auth/oidc/callback"


def _with_client_id(url: str, client_id: str) -> str:
    """Add `client_id` to a logout URL that doesn't carry it yet.

    Keycloak needs either `id_token_hint` or `client_id` to end the session;
    Securo keeps only its own JWT, so the client id is what it can send.
    """
    parts = urlsplit(url)
    query = parse_qsl(parts.query, keep_blank_values=True)
    if client_id and not any(key == "client_id" for key, _ in query):
        query.append(("client_id", client_id))
    return urlunsplit(parts._replace(query=urlencode(query)))


def _safe_logout_url(url: str, client_id: str) -> str:
    """`_with_client_id`, but an unparsable URL answers "" instead of raising.

    `urlsplit` raises `ValueError` on a broken URL (`https://[broken`). The
    local sign-out already happened by then, so the logout-url route must
    keep answering rather than fail over a logout hint.
    """
    try:
        return _with_client_id(url, client_id)
    except ValueError:
        return ""


_LOGOUT_URL_TTL = 300.0
# A discovery that failed is cached too, but briefly: caching the empty answer
# for the full TTL turned one hiccup into five minutes without provider logout
# (#1639). Long enough to spare a down provider a burst of sign-outs.
_LOGOUT_URL_FAILURE_TTL = 30.0
# The sign-out waits on this answer and the browser gives up at 10 s; the
# discovery has to answer well inside it, or the redirect is silently skipped
# (#1623). A hung lookup is cached too, so it does not delay every sign-out.
_LOGOUT_DISCOVERY_TIMEOUT = 3.0
# (monotonic time, discovery url + client id it was read for, resolved URL,
# whether the discovery answered at all)
_logout_url_cache: tuple[float, str, str, bool] | None = None


def _loggable_url(url: str) -> str:
    """`url` with only scheme, host, port and path, for a log line.

    A discovery URL can carry a credential in its userinfo or a token in its
    query; neither belongs in the log. Only the log sees this: discovery keeps
    reading the configured URL as it is.
    """
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        netloc = f"{host}:{parts.port}" if parts.port else host
    except ValueError:
        return "<unparsable discovery URL>"
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def _logout_failure_reason(error: BaseException) -> str:
    """Why discovery failed, in words an operator can act on. The caller
    masks the discovery URL in it; the client secret is not read here."""
    if isinstance(error, (asyncio.TimeoutError, TimeoutError)):
        return f"discovery timed out after {_LOGOUT_DISCOVERY_TIMEOUT:g}s"
    if isinstance(error, httpx.HTTPStatusError):
        return f"discovery answered HTTP {error.response.status_code}"
    if isinstance(error, httpx.HTTPError):
        return f"discovery request failed ({type(error).__name__}: {error})"
    if isinstance(error, HTTPException):
        return f"discovery is not available (HTTP {error.status_code}: {error.detail})"
    return f"discovery failed ({type(error).__name__}: {error})"


async def _provider_logout_url() -> str:
    """Where to send the browser so the provider's own session ends (#1623).

    An explicit `OIDC_LOGOUT_URL` wins; otherwise the discovery document's
    `end_session_endpoint`. Cached because the route is public and the document
    rarely changes: a few minutes for an answer, seconds for a failure, so one
    hiccup does not disable provider sign-out for long (#1639). Every failure
    answers "": the local sign-out already happened and must never wait on the
    provider.

    A failure is logged once, where it is cached: `/logout-url` takes no
    authentication, so a down provider would otherwise write one line per
    call. Until the cache window ends, sign-out is local-only and this
    warning is the only sign of it. This is the only route that talks to the
    provider; `/config` must stay local, because the sign-in page blocks on
    it to decide what to show.
    """
    global _logout_url_cache
    settings = get_settings()
    if not settings.oidc_login_available:
        return ""
    if settings.oidc_logout_url:
        return _safe_logout_url(settings.oidc_logout_url, settings.oidc_client_id)

    cache_key = f"{settings.oidc_discovery_url}|{settings.oidc_client_id}"
    now = time.monotonic()
    if _logout_url_cache is not None and _logout_url_cache[1] == cache_key:
        cached_at, _cached_key, cached_url, discovery_answered = _logout_url_cache
        ttl = _LOGOUT_URL_TTL if discovery_answered else _LOGOUT_URL_FAILURE_TTL
        if now - cached_at < ttl:
            return cached_url
    failure_reason: str | None = None
    try:
        discovery = await asyncio.wait_for(
            _discover(), timeout=_LOGOUT_DISCOVERY_TIMEOUT
        )
        raw_endpoint = discovery.get("end_session_endpoint") if isinstance(discovery, dict) else None
        endpoint = raw_endpoint if isinstance(raw_endpoint, str) else ""
    # Every failure has the same answer, including the ones httpx raises
    # outside HTTPError: InvalidURL for an unparsable URL, and an
    # ExceptionGroup(OverflowError) for an out-of-range port.
    except Exception as exc:
        endpoint = ""
        discovery_answered = False
        failure_reason = _logout_failure_reason(exc)
    else:
        discovery_answered = True
    url = _safe_logout_url(endpoint, settings.oidc_client_id) if endpoint else ""
    if failure_reason is None and endpoint and not url:
        failure_reason = "the end_session_endpoint is not a usable URL"
    if failure_reason is not None:
        raw_url = settings.oidc_discovery_url
        log_url = _loggable_url(raw_url)
        # An httpx error can quote the URL it was asked for; mask it there too.
        if raw_url:
            failure_reason = failure_reason.replace(raw_url, log_url)
        logger.warning(
            "OIDC logout discovery failed for %s: %s. SSO sign-out stays off "
            "until it answers; the empty answer is cached and retried when "
            "the window ends.",
            log_url,
            failure_reason,
        )
    _logout_url_cache = (now, cache_key, url, discovery_answered)
    return url


@router.get("/config", response_model=OIDCConfigResponse)
async def oidc_config():
    settings = get_settings()
    return OIDCConfigResponse(
        enabled=settings.oidc_login_available,
        provider_name=settings.oidc_provider_name or "OIDC",
        local_auth_enabled=settings.local_auth_enabled,
        password_reset_enabled=settings.email_enabled,
        app_redirect_uris=(
            oidc_app_service.allowed_redirect_uris() if settings.oidc_login_available else []
        ),
    )


@router.get("/logout-url", response_model=OIDCLogoutUrlResponse)
async def oidc_logout_url():
    """Only the sign-out asks this: it may reach the provider (#1623)."""
    return OIDCLogoutUrlResponse(logout_url=await _provider_logout_url())


@router.get("/login")
async def oidc_login(
    app_redirect_uri: str | None = Query(None),
    app_code_challenge: str | None = Query(None),
):
    settings = get_settings()
    if not settings.oidc_client_id:
        raise HTTPException(status_code=500, detail="OIDC_CLIENT_ID is required")
    try:
        app_return = oidc_app_service.app_return(app_redirect_uri, app_code_challenge)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    discovery = await _discover()
    authorization_endpoint = discovery.get("authorization_endpoint")
    if not authorization_endpoint:
        raise HTTPException(status_code=500, detail="OIDC discovery is missing authorization_endpoint")

    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    code_verifier = secrets.token_urlsafe(64)
    code_challenge = base64.urlsafe_b64encode(
        hashlib.sha256(code_verifier.encode()).digest()
    ).rstrip(b"=").decode()
    state_data: dict[str, Any] = {"nonce": nonce, "code_verifier": code_verifier}
    if app_return is not None:
        state_data["app"] = app_return
    r = await get_redis()
    await r.set(
        f"oidc_state:{state}",
        json.dumps(state_data),
        ex=OIDC_STATE_TTL,
    )

    params = {
        "client_id": settings.oidc_client_id,
        "redirect_uri": _redirect_uri(),
        "response_type": "code",
        "scope": settings.oidc_scopes,
        "state": state,
        "nonce": nonce,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    return RedirectResponse(f"{authorization_endpoint}?{urlencode(params)}")


async def _exchange_code(discovery: dict[str, Any], code: str, code_verifier: str) -> dict[str, Any]:
    settings = get_settings()
    token_endpoint = discovery.get("token_endpoint")
    if not token_endpoint:
        raise HTTPException(status_code=500, detail="OIDC discovery is missing token_endpoint")
    data = {
        "grant_type": "authorization_code",
        "client_id": settings.oidc_client_id,
        "client_secret": settings.oidc_client_secret.get_secret_value(),
        "code": code,
        "redirect_uri": _redirect_uri(),
        "code_verifier": code_verifier,
    }
    async with httpx.AsyncClient(timeout=10) as client:
        response = await client.post(token_endpoint, data=data)
        response.raise_for_status()
        return response.json()


async def _fetch_userinfo(discovery: dict[str, Any], access_token: str) -> dict[str, Any]:
    userinfo_endpoint = discovery.get("userinfo_endpoint")
    if not userinfo_endpoint:
        return {}
    async with httpx.AsyncClient(timeout=10) as client:
        response = await client.get(userinfo_endpoint, headers={"Authorization": f"Bearer {access_token}"})
        response.raise_for_status()
        return response.json()


# Asymmetric algorithms an OIDC provider may sign id_tokens with.
_OIDC_ALGORITHMS = frozenset(
    {"RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"}
)


def _at_hash_matches(claims: dict[str, Any], key: dict[str, Any], algorithm: str, access_token: str) -> bool:
    """OIDC Core 3.1.3.6: `at_hash` is the base64url left half of the access
    token's hash, using the id_token algorithm's hash (SHAKE256 for Ed448).
    No claim, nothing to check."""
    if "at_hash" not in claims:
        return True
    at_hash = claims["at_hash"]
    if not access_token or not isinstance(at_hash, str):
        return False
    try:
        data = access_token.encode("utf-8")
        claimed = at_hash.encode("utf-8")
    except UnicodeEncodeError:
        # A lone surrogate can never match a base64url hash.
        return False
    if algorithm == "EdDSA" and key.get("crv") == "Ed448":
        digest = hashlib.shake_256(data).digest(114)
    elif algorithm == "EdDSA":
        digest = hashlib.sha512(data).digest()
    else:
        digest = hashlib.new(f"sha{algorithm[2:]}", data).digest()
    expected = base64.urlsafe_b64encode(digest[: len(digest) // 2]).rstrip(b"=")
    return hmac.compare_digest(expected, claimed)


async def _decode_id_token(
    discovery: dict[str, Any], id_token: str, nonce: str, access_token: str = ""
) -> dict[str, Any]:
    settings = get_settings()
    jwks_uri = discovery.get("jwks_uri")
    issuer = discovery.get("issuer")
    if not jwks_uri or not issuer:
        raise HTTPException(status_code=500, detail="OIDC discovery is missing jwks_uri or issuer")
    async with httpx.AsyncClient(timeout=10) as client:
        response = await client.get(jwks_uri)
        response.raise_for_status()
        jwks = response.json()
    try:
        headers = jwt.get_unverified_header(id_token)
    except jwt.InvalidTokenError as exc:
        raise InvalidProviderAnswer(status_code=400, detail="Invalid OIDC id_token") from exc
    key = next((k for k in jwks.get("keys", []) if k.get("kid") == headers.get("kid")), None)
    if key is None:
        raise InvalidProviderAnswer(status_code=400, detail="OIDC signing key not found")
    # The algorithm comes from the provider's key, never from the token's
    # header, and only asymmetric ones: an HS* token signed with the public
    # key is refused.
    algorithm = key.get("alg", "RS256")
    if not isinstance(algorithm, str) or algorithm not in _OIDC_ALGORITHMS:
        raise InvalidProviderAnswer(status_code=400, detail="Invalid OIDC id_token")
    try:
        claims = jwt.decode(
            id_token,
            jwt.PyJWK(key, algorithm=algorithm),
            algorithms=[algorithm],
            audience=settings.oidc_client_id,
            issuer=issuer,
            # An `iat` a second ahead of our clock is the provider's clock,
            # not an attack; python-jose never refused it either.
            options={"verify_iat": False},
        )
    except jwt.PyJWTError as exc:
        raise InvalidProviderAnswer(status_code=400, detail="Invalid OIDC id_token") from exc
    if not _at_hash_matches(claims, key, algorithm, access_token):
        raise InvalidProviderAnswer(status_code=400, detail="Invalid OIDC id_token")
    if claims.get("nonce") != nonce:
        raise InvalidProviderAnswer(status_code=400, detail="Invalid OIDC nonce")
    return claims


def _claim_values(payload: dict[str, Any], claim_name: str) -> set[str]:
    value: Any = payload
    for part in claim_name.split("."):
        if isinstance(value, dict):
            value = value.get(part)
        else:
            return set()
    if value is None:
        return set()
    if isinstance(value, str):
        return {value}
    if isinstance(value, (list, tuple, set)):
        return {str(item) for item in value}
    return {str(value)}


def _parse_workspace_role_map(raw: str) -> dict[str, str]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=500, detail="OIDC_WORKSPACE_ROLE_MAP must be valid JSON") from exc
    if not isinstance(parsed, dict):
        raise HTTPException(status_code=500, detail="OIDC_WORKSPACE_ROLE_MAP must be a JSON object")
    role_map = {str(k): str(v).lower() for k, v in parsed.items()}
    invalid = sorted({role for role in role_map.values() if role not in WORKSPACE_ROLES})
    if invalid:
        raise HTTPException(
            status_code=500,
            detail=f"OIDC_WORKSPACE_ROLE_MAP contains invalid Securo roles: {', '.join(invalid)}",
        )
    return role_map


def _desired_workspace_role(provider_roles: set[str], role_map: dict[str, str]) -> str | None:
    role_rank = {"viewer": 1, "editor": 2, "owner": 3}
    matches = [role_map[role] for role in provider_roles if role in role_map]
    if not matches:
        return None
    return max(matches, key=lambda role: role_rank[role])


OIDC_EXISTING_USER_LINK_MODES = {"disabled", "verified_email", "email"}


async def _sync_oidc_roles(user: User, merged_claims: dict[str, Any], session: AsyncSession) -> None:
    settings = get_settings()
    if not settings.oidc_sync_roles:
        return
    provider_roles = _claim_values(merged_claims, settings.oidc_roles_claim)
    admin_roles = {role.strip() for role in settings.oidc_admin_roles.split(",") if role.strip()}
    if admin_roles:
        user.is_superuser = bool(provider_roles & admin_roles)
        session.add(user)

    role_map = _parse_workspace_role_map(settings.oidc_workspace_role_map)
    desired_role = _desired_workspace_role(provider_roles, role_map)
    if desired_role is None:
        return

    workspace_result = await session.execute(
        select(Workspace)
        .join(WorkspaceMember, WorkspaceMember.workspace_id == Workspace.id)
        .where(
            WorkspaceMember.user_id == user.id,
            Workspace.kind == "personal",
            Workspace.created_by_user_id == user.id,
        )
        .limit(1)
    )
    workspace = workspace_result.scalar_one_or_none()
    if workspace is None:
        return
    member_result = await session.execute(
        select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == workspace.id,
            WorkspaceMember.user_id == user.id,
        )
    )
    member = member_result.scalar_one_or_none()
    if member is not None and member.role != desired_role:
        if workspace.kind == "personal" and member.role == "owner" and desired_role != "owner":
            return
        member.role = desired_role
        session.add(member)


async def _link_existing_account(
    user: User,
    *,
    issuer: str,
    subject: str,
    email_verified: Any,
    link_mode: str,
    merged: dict[str, Any],
    session: AsyncSession,
) -> User:
    """Attach this OIDC identity to an account the login found but did not
    create.

    The same checks apply whether the lookup found the account or a concurrent
    request created it between that lookup and the insert: an account already
    linked to another identity is refused, the link mode decides whether an
    unlinked account may be attached, and the verified-email policy is honoured.
    Nothing else of the account is touched: its preferences, workspace and
    wallet belong to the person who already signed up.
    """
    if user.oidc_issuer or user.oidc_subject:
        # A concurrent request for this same identity won the race: the
        # identity is already where it belongs, so this is a login.
        if user.oidc_issuer != issuer or user.oidc_subject != subject:
            raise HTTPException(status_code=403, detail="OIDC identity is linked to a different account")
    else:
        if link_mode == "disabled":
            raise HTTPException(status_code=403, detail="Existing account is not linked to this OIDC identity")
        if link_mode == "verified_email" and email_verified not in (True, "true"):
            raise HTTPException(status_code=400, detail="OIDC email is not verified")
        user.oidc_issuer = issuer
        user.oidc_subject = subject
        session.add(user)
    await _sync_oidc_roles(user, merged, session)
    await session.commit()
    await session.refresh(user)
    return user


class _OIDCUserCreate(schemas.BaseUserCreate):
    """The account row the OIDC sign-up inserts, identity and all.

    The identity and the preferences travel with the insert so the row is never
    visible without them: a concurrent sign-in that read the account between
    the insert and a later update would find it unlinked, and would either
    refuse it (the default link mode) or claim it as its own.
    """

    preferences: dict[str, Any] | None = None
    oidc_issuer: str | None = None
    oidc_subject: str | None = None
    # The password below is a throwaway the person never sees.
    password_set_at: datetime | None = None


async def _get_or_create_oidc_user(
    claims: dict[str, Any],
    userinfo: dict[str, Any],
    issuer: str,
    session: AsyncSession,
    user_manager: UserManager,
) -> User:
    settings = get_settings()
    if userinfo.get("sub") is not None and userinfo.get("sub") != claims.get("sub"):
        raise InvalidProviderAnswer(status_code=400, detail="OIDC userinfo subject does not match id_token subject")
    # Userinfo is fetched with a bearer token, but the id_token is the signed,
    # audience-validated source of truth. Let signed claims win for overlapping
    # identity and authorization fields such as email, email_verified, and groups.
    merged = {**userinfo, **claims}
    subject = merged.get("sub")
    if not subject:
        raise InvalidProviderAnswer(status_code=400, detail="OIDC provider did not return a subject claim")
    subject = str(subject)
    if not issuer:
        raise HTTPException(status_code=500, detail="OIDC discovery is missing issuer")

    link_mode = settings.oidc_existing_user_link_mode
    if link_mode not in OIDC_EXISTING_USER_LINK_MODES:
        raise HTTPException(status_code=500, detail="OIDC_EXISTING_USER_LINK_MODE must be disabled, verified_email, or email")

    linked = await session.execute(select(User).where(User.oidc_issuer == issuer, User.oidc_subject == subject))
    user = linked.scalar_one_or_none()
    if user is not None:
        await _sync_oidc_roles(user, merged, session)
        await session.commit()
        await session.refresh(user)
        return user

    email = merged.get("email")
    if not email:
        raise HTTPException(status_code=400, detail="OIDC provider did not return an email claim")
    # Keep the spelling the provider sent for every lookup: the resolver picks
    # the row written exactly that way when an instance holds two accounts for
    # one mailbox (#568). Only the account created here is stored in lower
    # case, so a new row never comes in shouting.
    email = str(EmailStr._validate(email))
    email_verified = merged.get("email_verified")

    # One address can name two accounts on an instance built before the
    # case-insensitive checks (#568); the resolver answers one of them instead
    # of raising, and picks the row written in this spelling when there is one.
    user = await account_lookup_service.find_account_by_email(session, email)
    if user is not None:
        return await _link_existing_account(
            user,
            issuer=issuer,
            subject=subject,
            email_verified=email_verified,
            link_mode=link_mode,
            merged=merged,
            session=session,
        )
    if settings.oidc_require_verified_email and email_verified not in (True, "true"):
        raise HTTPException(status_code=400, detail="OIDC email is not verified")
    if not await admin_service.is_registration_enabled(session):
        raise HTTPException(status_code=403, detail="Registration is disabled")
    if not settings.oidc_auto_register:
        raise HTTPException(status_code=403, detail="No local account is linked to this OIDC identity")

    display_name = merged.get("name") or merged.get("preferred_username") or email.split("@", 1)[0]
    preferences = {
        "language": "en",
        "date_format": "MM/DD/YYYY",
        "timezone": "UTC",
        "currency_display": settings.default_currency,
        "display_name": display_name,
        "auth_provider": settings.oidc_provider_name,
    }
    provider_roles = _claim_values(merged, settings.oidc_roles_claim)
    admin_roles = {role.strip() for role in settings.oidc_admin_roles.split(",") if role.strip()}
    user_create = _OIDCUserCreate(
        email=email.lower(),
        password=secrets.token_urlsafe(32),
        password_set_at=None,
        is_verified=True,
        is_superuser=bool(settings.oidc_sync_roles and admin_roles and provider_roles & admin_roles),
        preferences=preferences,
        oidc_issuer=issuer,
        oidc_subject=subject,
    )
    try:
        user = await user_manager.create(user_create, safe=True, request=None)
    except (UserAlreadyExists, IntegrityError) as conflict:
        # A concurrent request created the account between the lookup above and
        # this insert, so it is an existing account now. The failed insert left
        # the session unusable, so roll it back and look the row up again — by
        # the identity first, since the winner may carry another address, then
        # by the address through the same resolver that read it before (#568).
        # Apply the same checks instead of claiming it, overwriting its
        # preferences and provisioning a second workspace and wallet for it
        # (#572).
        await session.rollback()
        winner = (
            await session.execute(select(User).where(User.oidc_issuer == issuer, User.oidc_subject == subject))
        ).scalar_one_or_none()
        if winner is None:
            winner = await account_lookup_service.find_account_by_email(session, email)
        if winner is None:
            raise conflict
        return await _link_existing_account(
            winner,
            issuer=issuer,
            subject=subject,
            email_verified=email_verified,
            link_mode=link_mode,
            merged=merged,
            session=session,
        )

    db_session = user_manager.db_session
    workspace = await create_personal_workspace_for_user(db_session, user)
    wallet = Account(
        user_id=user.id,
        workspace_id=workspace.id,
        name="Wallet",
        type="checking",
        balance=0,
        currency=settings.default_currency,
    )
    db_session.add(wallet)
    await db_session.commit()
    await create_default_categories(db_session, user.id, "en", workspace_id=workspace.id)
    await create_default_rules(db_session, user.id, "en", workspace_id=workspace.id)
    await _sync_oidc_roles(user, merged, db_session)
    await db_session.commit()
    await db_session.refresh(user)
    return user


async def _signed_in_user(
    code: str, state_data: dict[str, Any], session: AsyncSession, user_manager: UserManager
) -> User:
    """The account behind the code the provider sent back."""
    discovery = await _discover()
    token_response = await _exchange_code(discovery, code, state_data.get("code_verifier", ""))
    id_token = token_response.get("id_token")
    if not id_token:
        raise InvalidProviderAnswer(status_code=400, detail="OIDC provider did not return an id_token")
    claims = await _decode_id_token(
        discovery, id_token, state_data["nonce"], token_response.get("access_token", "")
    )
    userinfo = await _fetch_userinfo(discovery, token_response.get("access_token", ""))
    user = await _get_or_create_oidc_user(claims, userinfo, discovery.get("issuer", ""), session, user_manager)
    if not user.is_active:
        raise HTTPException(status_code=403, detail="User is inactive")
    return user


# RFC 6749, section 4.1.2.1, without `access_denied`: the provider failed or
# refused the request itself, so the person did not cancel anything.
_PROVIDER_FAILURES = frozenset(
    {
        "invalid_request",
        "invalid_scope",
        "server_error",
        "temporarily_unavailable",
        "unauthorized_client",
        "unsupported_response_type",
    }
)


def _app_error(exc: Exception) -> dict[str, str]:
    """What the app is told when the sign-in fails. A refusal carries its
    reason; a failure of the server or the provider does not."""
    refused = isinstance(exc, HTTPException) and exc.status_code < 500
    if refused and not isinstance(exc, InvalidProviderAnswer):
        return {"error": "access_denied", "error_description": str(exc.detail)}
    # Our own wording, or only the kind: an httpx message can quote a URL that
    # holds a credential. An unexpected failure needs its traceback to be found.
    expected = isinstance(exc, (HTTPException, httpx.HTTPError))
    logger.warning(
        "OIDC sign-in from an app failed (%s)",
        exc.detail if isinstance(exc, HTTPException) else type(exc).__name__,
        exc_info=None if expected else exc,
    )
    return {"error": "server_error"}


@router.get("/callback")
async def oidc_callback(
    code: str | None = Query(None),
    state: str = Query(...),
    error: str | None = Query(None),
    session: AsyncSession = Depends(get_async_session),
    user_manager: UserManager = Depends(get_user_manager),
):
    r = await get_redis()
    state_key = f"oidc_state:{state}"
    raw_state = await r.get(state_key)
    if raw_state is None:
        raise HTTPException(status_code=400, detail="Invalid or expired OIDC state")
    await r.delete(state_key)
    if isinstance(raw_state, bytes):
        raw_state = raw_state.decode()
    state_data = json.loads(raw_state)
    app_return = state_data.get("app")

    if code is None:
        # The person cancelled, the provider refused them, or it failed.
        if app_return is None:
            raise HTTPException(status_code=422, detail="OIDC provider did not return a code")
        app_error = "access_denied"
        if error in _PROVIDER_FAILURES:
            logger.warning("OIDC provider answered an app sign-in with %s", error)
            app_error = "server_error"
        return RedirectResponse(
            oidc_app_service.return_url(app_return["redirect_uri"], error=app_error)
        )
    try:
        user = await _signed_in_user(code, state_data, session, user_manager)
        if app_return is not None:
            app_code = await oidc_app_service.issue_code(user, app_return["code_challenge"])
            return RedirectResponse(
                oidc_app_service.return_url(app_return["redirect_uri"], code=app_code)
            )
    except Exception as exc:
        if app_return is None:
            raise
        # Whatever failed (a provider answering a page instead of JSON, Redis
        # down): on an error page in the browser, the person never gets back.
        return RedirectResponse(
            oidc_app_service.return_url(app_return["redirect_uri"], **_app_error(exc))
        )
    token = await get_jwt_strategy().write_token(user)
    frontend_url = get_settings().frontend_url.rstrip("/")
    return RedirectResponse(f"{frontend_url}/auth/oidc/callback#access_token={token}&token_type=bearer")


@router.post(
    "/app-token", response_model=OIDCAppTokenResponse, dependencies=[Depends(login_rate_limit)]
)
async def oidc_app_token(
    data: OIDCAppTokenRequest, session: AsyncSession = Depends(get_async_session)
):
    """The app's last step: its one-time code for a session (ADR 0108)."""
    token = await oidc_app_service.redeem_code(session, data.code, data.code_verifier)
    if token is None:
        raise HTTPException(status_code=400, detail="Invalid or expired code")
    return OIDCAppTokenResponse(access_token=token)
