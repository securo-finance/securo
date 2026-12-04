"""Notifications sent by providers, signed instead of signed in.

Imported and mounted only when PLUGGY_WEBHOOK_SECRET is set (ADR 0004).
"""
import logging

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import redis as redis_core
from app.core.config import get_settings
from app.core.database import get_async_session
from app.core.rate_limit import RateLimiter
from app.services import pluggy_webhook_service as webhook
from app.services.provider_settings import resolve_settings
from app.worker import celery_app

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/webhooks", tags=["webhooks"])

# Pluggy delivers from a handful of addresses, and a sync of many items at once
# sends a burst: the ceiling is there for a flood, not for Pluggy's own pace.
pluggy_webhook_rate_limit = RateLimiter(
    max_requests=1200, window_seconds=60, scope="pluggy_webhook", unavailable_status=503
)

_TRY_AGAIN = "Temporarily unavailable"


@router.post(
    "/pluggy",
    dependencies=[Depends(pluggy_webhook_rate_limit)],
    status_code=status.HTTP_202_ACCEPTED,
)
async def pluggy_webhook(
    request: Request,
    session: AsyncSession = Depends(get_async_session),
) -> Response:
    # The signature covers the bytes as they arrived: nothing is parsed before
    # it is checked.
    raw_body = await request.body()
    if not webhook.signature_is_valid(
        raw_body,
        request.headers.get(webhook.SIGNATURE_HEADER),
        webhook.secrets(get_settings()),
    ):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid signature")

    notification = webhook.parse(raw_body)
    if notification is None:
        return Response(status_code=status.HTTP_200_OK)

    try:
        # The client id may be stored by an administrator instead of the env.
        if webhook.is_for_another_client(notification, await resolve_settings(session)):
            logger.warning("Pluggy webhook for another client id ignored (event %s)", notification.event_id)
            return Response(status_code=status.HTTP_200_OK)
        work = await webhook.work_for(session, notification)
    except SQLAlchemyError as exc:
        # Ours and temporary: a 5xx makes Pluggy send it again.
        logger.exception("Pluggy webhook could not read the connections")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=_TRY_AGAIN) from exc

    key = webhook.dedupe_key(notification.event_id)
    try:
        redis = await redis_core.get_redis()
        first = await redis.set(key, "1", nx=True, ex=webhook.DEDUPE_TTL_SECONDS)
    except RedisError as exc:
        logger.exception("Pluggy webhook could not record event %s", notification.event_id)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=_TRY_AGAIN) from exc
    if not first:
        return Response(status_code=status.HTTP_200_OK)
    if not work:
        return Response(status_code=status.HTTP_200_OK)

    try:
        for item in work:
            celery_app.send_task(item.task, args=item.args)
    except Exception as exc:
        # The broker is down: forget the event so Pluggy's retry is not taken
        # for a duplicate.
        logger.exception("Pluggy webhook could not queue event %s", notification.event_id)
        try:
            await redis.delete(key)
        except RedisError:
            logger.exception("Pluggy webhook could not forget event %s", notification.event_id)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=_TRY_AGAIN) from exc
    return Response(status_code=status.HTTP_202_ACCEPTED)
