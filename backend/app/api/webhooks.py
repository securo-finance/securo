"""Notifications sent by providers, signed instead of signed in.

Imported and mounted only when PLUGGY_WEBHOOK_SECRET is set (ADR 0004).
"""
import logging

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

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
    settings = get_settings()
    if not webhook.signature_is_valid(
        raw_body,
        request.headers.get(webhook.SIGNATURE_HEADER),
        webhook.secrets(settings),
    ):
        if webhook.signature_failure_is_temporary(settings):
            # A rotation is under way: Pluggy retries a 503, never a 401.
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=_TRY_AGAIN)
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

    try:
        delivery = await webhook.deliver(notification, work, celery_app.send_task)
    except webhook.TryAgainLater as exc:
        logger.exception("Pluggy webhook will be retried (event %s)", notification.event_id)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=_TRY_AGAIN) from exc
    if delivery is webhook.Delivery.QUEUED:
        return Response(status_code=status.HTTP_202_ACCEPTED)
    return Response(status_code=status.HTTP_200_OK)
