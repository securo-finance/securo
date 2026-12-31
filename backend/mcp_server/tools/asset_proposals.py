"""MCP proposal tools for manual/growth assets (#1260)."""

from __future__ import annotations

import uuid
from datetime import date as _date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import Numeric, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.core.config import get_settings
from app.core.currency import (
    UnsupportedCurrency,
    check_transaction_currency,
    parse_supported_currency,
    same_currency,
)
from app.core.money import bounded_asset_value, bounded_money
from app.models.asset import Asset
from app.models.asset_group import AssetGroup
from app.models.asset_transaction import AssetTransaction
from app.models.asset_value import COST_SOURCE, MARKET_HISTORY_SOURCE, AssetValue
from app.models.user import User
from app.schemas.asset import AssetCreate, AssetUpdate, AssetValueCreate
from app.services import asset_service
from app.services.asset_purchase_lots import (
    PurchaseLot,
    cumulative_by_date,
    lots_from_transactions,
    plan_cost_history,
    ticker_key,
)
from mcp_server.auth import CallContext
from mcp_server.registry import tool
from mcp_server.tools._helpers import (
    like_literal,
    num,
    parse_bool,
    parse_date,
    parse_uuid,
    parse_uuid_list,
    resolve_workspace_id,
)
from mcp_server.tools.proposals import _APPLY_FIELD, _PROPOSAL_PREFACE, _can_apply

_ASSET_TYPES = (
    "real_estate",
    "vehicle",
    "valuable",
    "investment",
    "stock",
    "etf",
    "crypto",
    "fund",
    "other",
)
_VALUATION_METHODS = ("manual", "growth_rule")
_GROWTH_TYPES = ("percentage", "absolute")
_GROWTH_FREQUENCIES = ("daily", "weekly", "monthly", "yearly")


def _finite_decimal(
    value: float,
    field: str,
    *,
    allow_zero: bool = True,
    allow_negative: bool = False,
) -> Decimal:
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a number")
    dec = Decimal(str(value))
    if not dec.is_finite():
        raise ValueError(f"{field} must be finite")
    if not allow_negative:
        if allow_zero and dec < 0:
            raise ValueError(f"{field} cannot be negative")
        if not allow_zero and dec <= 0:
            raise ValueError(f"{field} must be greater than zero")
    elif not allow_zero and dec == 0:
        raise ValueError(f"{field} cannot be zero")
    return dec


def _bounded_asset_numeric(
    value: Decimal,
    field: str,
    column_name: str,
    *,
    allow_zero: bool = True,
) -> Decimal:
    col_type = Asset.__table__.c[column_name].type
    if not isinstance(col_type, Numeric) or col_type.precision is None or col_type.scale is None:
        return value
    integer_digits = col_type.precision - col_type.scale
    quantum = Decimal(1).scaleb(-col_type.scale)
    ceiling = Decimal(10) ** integer_digits - quantum
    rounded = value.quantize(quantum, rounding=ROUND_HALF_UP)
    if abs(rounded) > ceiling:
        raise ValueError(f"{field} must be at most {ceiling}")
    if not allow_zero and rounded <= 0:
        raise ValueError(f"{field} must be greater than zero")
    return rounded


async def _default_currency(session: AsyncSession, user_id: uuid.UUID) -> str:
    user = await session.get(User, user_id)
    if user and user.primary_currency:
        return user.primary_currency.upper()
    return get_settings().default_currency.upper()


async def _asset_tx_count(
    session: AsyncSession, asset_id: uuid.UUID, workspace_id: uuid.UUID
) -> int:
    return int(
        await session.scalar(
            select(func.count())
            .select_from(AssetTransaction)
            .where(
                AssetTransaction.asset_id == asset_id,
                AssetTransaction.workspace_id == workspace_id,
            )
        )
        or 0
    )


def _manual_asset_refusal(
    asset: Asset, tx_count: int, *, allow_synced: bool = False
) -> str | None:
    if asset.valuation_method == "market_price" or asset.ticker is not None:
        return "market-priced assets are not supported by this tool"
    if asset.average_price is not None or tx_count > 0:
        return (
            "ledger-backed assets cannot use this tool; record transactions in the ledger instead"
        )
    if not allow_synced and (asset.connection_id is not None or asset.source != "manual"):
        return "synced assets are managed by the provider connection"
    return None


async def _asset_snapshot(session: AsyncSession, asset: Asset) -> dict[str, Any]:
    read = await asset_service.get_asset(session, asset.id, asset.workspace_id)
    group_name: str | None = None
    if asset.group_id is not None:
        group = await session.get(AssetGroup, asset.group_id)
        if group is not None and group.workspace_id == asset.workspace_id:
            group_name = group.name
    return {
        "id": str(asset.id),
        "name": asset.name,
        "type": asset.type,
        "currency": asset.currency,
        "ticker": asset.ticker,
        "ticker_exchange": asset.ticker_exchange,
        "source": asset.source,
        "valuation_method": asset.valuation_method,
        "current_value": num(read.current_value) if read else None,
        "units": num(asset.units),
        "purchase_date": asset.purchase_date.isoformat() if asset.purchase_date else None,
        "purchase_price": num(asset.purchase_price),
        "sell_date": asset.sell_date.isoformat() if asset.sell_date else None,
        "sell_price": num(asset.sell_price),
        "growth_type": asset.growth_type,
        "growth_rate": num(asset.growth_rate),
        "growth_frequency": asset.growth_frequency,
        "growth_start_date": (
            asset.growth_start_date.isoformat() if asset.growth_start_date else None
        ),
        "group_id": str(asset.group_id) if asset.group_id else None,
        "group_name": group_name,
        "is_archived": bool(asset.is_archived),
    }


@tool(
    name="propose_create_asset",
    description=_PROPOSAL_PREFACE
    + (
        "Build a preview for creating a manual or growth-rule asset "
        "(real estate, vehicle, valuable, fixed-income/CDB, etc.). "
        "Market-priced ticker holdings are outside this tool's scope. "
        "Reports the implied gain/loss against purchase_price (from sell_price "
        "when given, else current_value). "
        "Warns on case-insensitive name collisions without blocking."
    ),
    parameters={
        "type": "object",
        "properties": {
            "name": {"type": "string", "minLength": 1, "maxLength": 255},
            "type": {"type": "string", "enum": list(_ASSET_TYPES)},
            "currency": {"type": "string", "pattern": "^[A-Za-z]{3}$"},
            "valuation_method": {
                "type": "string",
                "enum": list(_VALUATION_METHODS),
                "default": "manual",
            },
            "current_value": {"type": "number", "minimum": 0},
            "units": {"type": "number", "exclusiveMinimum": 0},
            "purchase_date": {"type": "string", "format": "date"},
            "purchase_price": {"type": "number", "minimum": 0},
            "sell_date": {"type": "string", "format": "date"},
            "sell_price": {"type": "number", "minimum": 0},
            "growth_type": {"type": "string", "enum": list(_GROWTH_TYPES)},
            "growth_rate": {"type": "number"},
            "growth_frequency": {"type": "string", "enum": list(_GROWTH_FREQUENCIES)},
            "growth_start_date": {"type": "string", "format": "date"},
            "group_id": {"type": "string", "format": "uuid"},
            "apply": _APPLY_FIELD,
        },
        "required": ["name", "type"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "assets"],
)
async def propose_create_asset(
    *,
    session: AsyncSession,
    ctx: CallContext,
    name: str,
    type: str,
    currency: str | None = None,
    valuation_method: str = "manual",
    current_value: float | None = None,
    units: float | None = None,
    purchase_date: str | None = None,
    purchase_price: float | None = None,
    sell_date: str | None = None,
    sell_price: float | None = None,
    growth_type: str | None = None,
    growth_rate: float | None = None,
    growth_frequency: str | None = None,
    growth_start_date: str | None = None,
    group_id: str | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    cleaned_name = name.strip()
    if not cleaned_name:
        return {"error": "name is required"}
    if len(cleaned_name) > 255:
        return {"error": "name must be at most 255 characters"}

    norm_type = type.strip().lower()
    if norm_type not in _ASSET_TYPES:
        return {"error": f"type must be one of: {', '.join(_ASSET_TYPES)}"}

    if valuation_method == "market_price":
        return {"error": "market_price assets are not supported by propose_create_asset"}
    if valuation_method not in _VALUATION_METHODS:
        return {"error": f"valuation_method must be one of: {', '.join(_VALUATION_METHODS)}"}

    try:
        norm_currency = parse_supported_currency(
            currency if currency is not None else await _default_currency(session, ctx.user_id)
        )
    except ValueError as exc:
        return {"error": str(exc)}

    try:
        dec_current = (
            bounded_asset_value(
                _finite_decimal(current_value, "current_value", allow_zero=True).quantize(
                    Decimal("0.000001"), rounding=ROUND_HALF_UP
                ),
                "current_value",
            )
            if current_value is not None
            else None
        )
        dec_units = (
            _bounded_asset_numeric(
                _finite_decimal(units, "units", allow_zero=False),
                "units",
                "units",
                allow_zero=False,
            )
            if units is not None
            else None
        )
        dec_purchase_price = (
            bounded_money(
                _finite_decimal(purchase_price, "purchase_price", allow_zero=True),
                "purchase_price",
                allow_zero=True,
            )
            if purchase_price is not None
            else None
        )
        dec_sell_price = (
            bounded_money(
                _finite_decimal(sell_price, "sell_price", allow_zero=True),
                "sell_price",
                allow_zero=True,
            )
            if sell_price is not None
            else None
        )
        dec_growth_rate = (
            _bounded_asset_numeric(
                _finite_decimal(growth_rate, "growth_rate", allow_zero=True, allow_negative=True),
                "growth_rate",
                "growth_rate",
                allow_zero=True,
            )
            if growth_rate is not None
            else None
        )
    except (ValueError, ArithmeticError) as exc:
        return {"error": str(exc)}

    try:
        parsed_purchase_date = parse_date(purchase_date) if purchase_date is not None else None
        parsed_sell_date = parse_date(sell_date) if sell_date is not None else None
        parsed_growth_start = (
            parse_date(growth_start_date) if growth_start_date is not None else None
        )
    except ValueError as exc:
        return {"error": f"invalid date: {exc}"}

    if (
        parsed_purchase_date is not None
        and parsed_sell_date is not None
        and parsed_purchase_date > parsed_sell_date
    ):
        return {"error": "purchase_date cannot be after sell_date"}

    if valuation_method == "growth_rule":
        if growth_type not in _GROWTH_TYPES:
            return {"error": "growth_type ('percentage' or 'absolute') is required for growth_rule"}
        if dec_growth_rate is None:
            return {"error": "growth_rate is required for growth_rule"}
        if growth_frequency not in _GROWTH_FREQUENCIES:
            return {
                "error": (
                    "growth_frequency ('daily', 'weekly', 'monthly', 'yearly') "
                    "is required for growth_rule"
                )
            }
        if dec_purchase_price is None and dec_current is None:
            return {"error": "purchase_price or current_value is required for growth_rule"}

    group_uuid: uuid.UUID | None = None
    group_name: str | None = None
    if group_id is not None and group_id != "":
        try:
            group_uuid = parse_uuid(group_id)
        except ValueError:
            return {"error": "group not found"}
        group = (
            await session.execute(
                select(AssetGroup).where(
                    AssetGroup.id == group_uuid,
                    AssetGroup.workspace_id == ws_id,
                )
            )
        ).scalar_one_or_none()
        if group is None:
            return {"error": "group not found"}
        group_name = group.name

    collision = (
        await session.execute(
            select(Asset.id, Asset.name).where(
                Asset.workspace_id == ws_id,
                Asset.name.ilike(like_literal(cleaned_name), escape="\\"),
            )
        )
    ).first()

    proposed: dict[str, Any] = {
        "name": cleaned_name,
        "type": norm_type,
        "currency": norm_currency,
        "valuation_method": valuation_method,
    }
    if dec_current is not None:
        proposed["current_value"] = float(dec_current)
    if dec_units is not None:
        proposed["units"] = float(dec_units)
    if parsed_purchase_date is not None:
        proposed["purchase_date"] = parsed_purchase_date.isoformat()
    if dec_purchase_price is not None:
        proposed["purchase_price"] = float(dec_purchase_price)
    if parsed_sell_date is not None:
        proposed["sell_date"] = parsed_sell_date.isoformat()
    if dec_sell_price is not None:
        proposed["sell_price"] = float(dec_sell_price)
    if growth_type is not None:
        proposed["growth_type"] = growth_type
    if dec_growth_rate is not None:
        proposed["growth_rate"] = float(dec_growth_rate)
    if growth_frequency is not None:
        proposed["growth_frequency"] = growth_frequency
    if parsed_growth_start is not None:
        proposed["growth_start_date"] = parsed_growth_start.isoformat()
    if group_uuid is not None:
        proposed["group_id"] = str(group_uuid)
        proposed["group_name"] = group_name

    preview: dict[str, Any] = {
        "kind": "create_asset",
        "proposed": proposed,
        **(
            {"name_collision": {"id": str(collision.id), "name": collision.name}}
            if collision is not None
            else {}
        ),
        "apply_endpoint": "POST /api/assets",
    }
    # A sold holding without a sale price has no known result.
    exit_value = dec_sell_price
    if exit_value is None and parsed_sell_date is None:
        exit_value = dec_current
    if dec_purchase_price is not None and exit_value is not None:
        preview["implied_gain_loss"] = {
            "amount": float(exit_value - dec_purchase_price),
            "currency": norm_currency,
            "basis": "sell_price" if dec_sell_price is not None else "current_value",
        }

    if _can_apply(ctx, apply):
        created = await asset_service.create_asset(
            session,
            ws_id,
            ctx.user_id,
            AssetCreate(
                name=cleaned_name,
                type=norm_type,
                currency=norm_currency,
                valuation_method=valuation_method,
                current_value=dec_current,
                units=dec_units,
                purchase_date=parsed_purchase_date,
                purchase_price=dec_purchase_price,
                sell_date=parsed_sell_date,
                sell_price=dec_sell_price,
                growth_type=growth_type,
                growth_rate=dec_growth_rate,
                growth_frequency=growth_frequency,
                growth_start_date=parsed_growth_start,
                group_id=group_uuid,
            ),
        )
        return {**preview, "applied": True, "id": str(created.id)}

    return preview


@tool(
    name="propose_update_asset",
    description=_PROPOSAL_PREFACE
    + (
        "Build a preview for updating a manual or growth-rule asset's metadata "
        "(name, type, currency, units, purchase/sell metadata, growth rule "
        "parameters, group_id — pass '' to ungroup — or regenerate_growth), "
        "ticker/ticker_exchange, or current_value, which records a manual value "
        "for current_value_date (default today), replacing that day's. Setting "
        "a ticker makes these asset tools refuse the holding afterwards. "
        "Eligibility refusals for market-priced, ticker-linked, synced, or "
        "ledger-backed holdings apply when building the proposal preview; "
        "applying via PATCH /api/assets/{asset_id} follows standard asset "
        "update semantics and always protects ledger-derived fields."
    ),
    parameters={
        "type": "object",
        "properties": {
            "asset_id": {"type": "string", "format": "uuid"},
            "name": {"type": "string", "minLength": 1, "maxLength": 255},
            "type": {"type": "string", "enum": list(_ASSET_TYPES)},
            "currency": {"type": "string", "pattern": "^[A-Za-z]{3}$"},
            "units": {"type": "number", "exclusiveMinimum": 0},
            "ticker": {"type": "string", "minLength": 1, "maxLength": 32},
            "ticker_exchange": {"type": "string", "minLength": 1, "maxLength": 32},
            "current_value": {"type": "number", "minimum": 0},
            "current_value_date": {"type": "string", "format": "date"},
            "purchase_date": {"type": "string", "format": "date"},
            "purchase_price": {"type": "number", "minimum": 0},
            "sell_date": {"type": "string", "format": "date"},
            "sell_price": {"type": "number", "minimum": 0},
            "growth_type": {"type": "string", "enum": list(_GROWTH_TYPES)},
            "growth_rate": {"type": "number"},
            "growth_frequency": {"type": "string", "enum": list(_GROWTH_FREQUENCIES)},
            "growth_start_date": {"type": "string", "format": "date"},
            "group_id": {
                "type": "string",
                "description": "Asset group UUID, or empty string '' to ungroup",
            },
            "regenerate_growth": {"type": "boolean", "default": False},
            "apply": _APPLY_FIELD,
        },
        "required": ["asset_id"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "assets"],
)
async def propose_update_asset(
    *,
    session: AsyncSession,
    ctx: CallContext,
    asset_id: str,
    name: str | None = None,
    type: str | None = None,
    currency: str | None = None,
    units: float | None = None,
    ticker: str | None = None,
    ticker_exchange: str | None = None,
    current_value: float | None = None,
    current_value_date: str | None = None,
    purchase_date: str | None = None,
    purchase_price: float | None = None,
    sell_date: str | None = None,
    sell_price: float | None = None,
    growth_type: str | None = None,
    growth_rate: float | None = None,
    growth_frequency: str | None = None,
    growth_start_date: str | None = None,
    group_id: str | None = None,
    regenerate_growth: bool = False,
    apply: bool = False,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    try:
        aid = parse_uuid(asset_id)
    except ValueError:
        return {"error": "asset not found"}
    asset = (
        await session.execute(
            select(Asset).where(Asset.id == aid, Asset.workspace_id == ws_id)
        )
    ).scalar_one_or_none()
    if asset is None:
        return {"error": "asset not found"}

    tx_count = await _asset_tx_count(session, asset.id, ws_id)
    refusal = _manual_asset_refusal(asset, tx_count)
    if refusal:
        return {"error": refusal}

    if regenerate_growth and asset.valuation_method != "growth_rule":
        return {"error": "regenerate_growth is only supported for growth_rule assets"}

    update_kwargs: dict[str, Any] = {}
    changes: dict[str, Any] = {}
    change_labels: dict[str, dict[str, str | None]] = {}

    if name is not None:
        cleaned = name.strip()
        if not cleaned:
            return {"error": "name cannot be empty"}
        if len(cleaned) > 255:
            return {"error": "name must be at most 255 characters"}
        if cleaned != asset.name:
            update_kwargs["name"] = cleaned
            changes["name"] = cleaned

    if type is not None:
        norm_type = type.strip().lower()
        if norm_type not in _ASSET_TYPES:
            return {"error": f"type must be one of: {', '.join(_ASSET_TYPES)}"}
        if norm_type != asset.type:
            update_kwargs["type"] = norm_type
            changes["type"] = norm_type

    if currency is not None:
        # The asset's own code is accepted as stored (even "qqq" from before
        # codes were checked), as PATCH /api/assets does; a new one must be
        # supported.
        try:
            norm_curr = check_transaction_currency(currency, asset.currency)
        except UnsupportedCurrency as exc:
            return {"error": str(exc)}
        if not same_currency(norm_curr, asset.currency):
            update_kwargs["currency"] = norm_curr
            changes["currency"] = norm_curr

    try:
        if units is not None:
            dec_units = _bounded_asset_numeric(
                _finite_decimal(units, "units", allow_zero=False),
                "units",
                "units",
                allow_zero=False,
            )
            if dec_units != asset.units:
                update_kwargs["units"] = dec_units
                changes["units"] = float(dec_units)
        if purchase_price is not None:
            dec_pp = _finite_decimal(purchase_price, "purchase_price", allow_zero=True)
            dec_pp = bounded_money(dec_pp, "purchase_price", allow_zero=True)
            if dec_pp != asset.purchase_price:
                update_kwargs["purchase_price"] = dec_pp
                changes["purchase_price"] = float(dec_pp)
        if sell_price is not None:
            dec_sp = _finite_decimal(sell_price, "sell_price", allow_zero=True)
            dec_sp = bounded_money(dec_sp, "sell_price", allow_zero=True)
            if dec_sp != asset.sell_price:
                update_kwargs["sell_price"] = dec_sp
                changes["sell_price"] = float(dec_sp)
        if growth_rate is not None:
            dec_gr = _bounded_asset_numeric(
                _finite_decimal(
                    growth_rate, "growth_rate", allow_zero=True, allow_negative=True
                ),
                "growth_rate",
                "growth_rate",
                allow_zero=True,
            )
            if dec_gr != asset.growth_rate:
                update_kwargs["growth_rate"] = dec_gr
                changes["growth_rate"] = float(dec_gr)
    except (ValueError, ArithmeticError) as exc:
        return {"error": str(exc)}

    for field_name, raw_date in (
        ("purchase_date", purchase_date),
        ("sell_date", sell_date),
        ("growth_start_date", growth_start_date),
    ):
        if raw_date is not None:
            try:
                parsed = parse_date(raw_date)
            except ValueError:
                return {"error": f"invalid {field_name} {raw_date!r}; use YYYY-MM-DD"}
            if parsed is None:
                return {"error": f"{field_name} cannot be empty"}
            if parsed != getattr(asset, field_name):
                update_kwargs[field_name] = parsed
                changes[field_name] = parsed.isoformat()

    if growth_type is not None:
        if growth_type not in _GROWTH_TYPES:
            return {"error": f"growth_type must be one of: {', '.join(_GROWTH_TYPES)}"}
        if growth_type != asset.growth_type:
            update_kwargs["growth_type"] = growth_type
            changes["growth_type"] = growth_type

    if growth_frequency is not None:
        if growth_frequency not in _GROWTH_FREQUENCIES:
            return {"error": f"growth_frequency must be one of: {', '.join(_GROWTH_FREQUENCIES)}"}
        if growth_frequency != asset.growth_frequency:
            update_kwargs["growth_frequency"] = growth_frequency
            changes["growth_frequency"] = growth_frequency

    if "purchase_date" in update_kwargs or "sell_date" in update_kwargs:
        effective_purchase = update_kwargs.get("purchase_date", asset.purchase_date)
        effective_sell = update_kwargs.get("sell_date", asset.sell_date)
        if effective_purchase is not None and effective_sell is not None and effective_purchase > effective_sell:
            return {"error": "purchase_date cannot be after sell_date"}

    if group_id is not None:
        current_group_name: str | None = None
        if asset.group_id is not None:
            cg = await session.get(AssetGroup, asset.group_id)
            if cg is not None and cg.workspace_id == ws_id:
                current_group_name = cg.name
        if group_id == "":
            if asset.group_id is not None:
                update_kwargs["group_id"] = None
                changes["group_id"] = None
                change_labels["group_id"] = {"before": current_group_name, "after": None}
        else:
            try:
                gid = parse_uuid(group_id)
            except ValueError:
                return {"error": "group not found"}
            group = (
                await session.execute(
                    select(AssetGroup).where(AssetGroup.id == gid, AssetGroup.workspace_id == ws_id)
                )
            ).scalar_one_or_none()
            if group is None:
                return {"error": "group not found"}
            if group.id != asset.group_id:
                update_kwargs["group_id"] = group.id
                changes["group_id"] = str(group.id)
                change_labels["group_id"] = {"before": current_group_name, "after": group.name}

    for field_name, raw_text in (("ticker", ticker), ("ticker_exchange", ticker_exchange)):
        if raw_text is None:
            continue
        cleaned_text = raw_text.strip()
        if field_name == "ticker":
            cleaned_text = cleaned_text.upper()
        if not cleaned_text:
            return {"error": f"{field_name} cannot be empty"}
        if len(cleaned_text) > 32:
            return {"error": f"{field_name} must be at most 32 characters"}
        if cleaned_text != getattr(asset, field_name):
            update_kwargs[field_name] = cleaned_text
            changes[field_name] = cleaned_text

    value_entry: AssetValueCreate | None = None
    same_date_values: list[float] = []
    if current_value is not None:
        try:
            value_date = parse_date(current_value_date) or app_today()
        except ValueError:
            return {
                "error": f"invalid current_value_date {current_value_date!r}; use YYYY-MM-DD"
            }
        if value_date > app_today():
            return {"error": "current_value_date cannot be in the future"}
        try:
            amount = bounded_asset_value(
                _finite_decimal(current_value, "current_value").quantize(
                    Decimal("0.000001"), rounding=ROUND_HALF_UP
                ),
                "current_value",
            )
        except (ValueError, ArithmeticError) as exc:
            return {"error": str(exc)}
        value_entry = AssetValueCreate(amount=amount, date=value_date)
        changes["value_entry"] = {"amount": float(amount), "date": value_date.isoformat()}
        same_date_values = [
            float(v)
            for v in await session.scalars(
                select(AssetValue.amount).where(
                    AssetValue.asset_id == asset.id,
                    AssetValue.workspace_id == ws_id,
                    AssetValue.date == value_date,
                    AssetValue.source.in_(("manual", "rule", COST_SOURCE)),
                )
            )
        ]
    elif current_value_date is not None:
        return {"error": "current_value_date requires current_value"}

    if not changes and not regenerate_growth:
        return {"error": "no changes provided"}

    regenerated_from: _date | None = None
    if regenerate_growth:
        fields = (
            "purchase_price",
            "purchase_date",
            "growth_type",
            "growth_rate",
            "growth_frequency",
            "growth_start_date",
        )
        try:
            rows = asset_service.regenerated_growth_values(
                asset.id,
                **{f: update_kwargs.get(f, getattr(asset, f)) for f in fields},
            )
        except (ValueError, ArithmeticError) as exc:
            return {"error": str(exc)}
        regenerated_from = min((row.date for row in rows), default=None)

    # Cost totals Apply deletes; the value's own day is in replaced_values.
    removed_totals: list[dict[str, Any]] = []
    value_day = value_entry.date if value_entry else None
    starts = [day for day in (regenerated_from, value_day) if day is not None]
    if starts:
        removed_totals = [
            row
            for row in await _cost_totals_from(session, asset, min(starts))
            if value_day is None or row["date"] != value_day.isoformat()
        ]

    target_snap = await _asset_snapshot(session, asset)
    preview: dict[str, Any] = {
        "kind": "update_asset",
        "target": target_snap,
        "changes": changes,
        **({"change_labels": change_labels} if change_labels else {}),
        "regenerate_growth": bool(regenerate_growth),
        **({"replaced_values": same_date_values} if same_date_values else {}),
        **({"removed_values": removed_totals} if removed_totals else {}),
        **(
            {
                "warnings": [
                    "with a ticker set, the MCP asset tools will refuse further changes "
                    "to this holding; its value stays manual"
                ]
            }
            if "ticker" in changes
            else {}
        ),
        "apply_endpoint": f"PATCH /api/assets/{asset.id}",
    }

    if _can_apply(ctx, apply):
        target_id = asset.id
        try:
            if update_kwargs or regenerate_growth:
                updated = await asset_service.update_asset(
                    session,
                    target_id,
                    ws_id,
                    ctx.user_id,
                    AssetUpdate(**update_kwargs),
                    regenerate_growth=bool(regenerate_growth),
                )
                if updated is None:
                    return {**preview, "error": "asset not found"}
            # After the update, so regenerated growth points don't overwrite it.
            if value_entry is not None:
                value = await asset_service.replace_asset_value_for_day(
                    session, target_id, ws_id, value_entry
                )
                if value is None:
                    return {**preview, "error": "asset not found"}
        except ValueError as exc:
            await session.rollback()
            return {**preview, "error": str(exc)}
        return {**preview, "applied": True, "id": str(target_id)}

    return preview


@tool(
    name="propose_archive_assets",
    description=_PROPOSAL_PREFACE
    + (
        "Build a preview for archiving or unarchiving one or more manual/growth "
        "assets. Refuses market-priced, synced, or ledger-backed holdings."
    ),
    parameters={
        "type": "object",
        "properties": {
            "asset_ids": {
                "type": "array",
                "items": {"type": "string", "format": "uuid"},
                "minItems": 1,
            },
            "is_archived": {"type": "boolean", "default": True},
            "apply": _APPLY_FIELD,
        },
        "required": ["asset_ids"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "assets"],
)
async def propose_archive_assets(
    *,
    session: AsyncSession,
    ctx: CallContext,
    asset_ids: list[str],
    is_archived: bool = True,
    apply: bool = False,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    try:
        parsed_ids = list(dict.fromkeys(parse_uuid_list(asset_ids) or []))
    except ValueError:
        return {"error": "invalid asset_ids"}
    if not parsed_ids:
        return {"error": "asset_ids is required"}

    rows = list(
        (
            await session.execute(
                select(Asset).where(
                    Asset.id.in_(parsed_ids),
                    Asset.workspace_id == ws_id,
                )
            )
        )
        .scalars()
        .all()
    )
    by_id = {a.id: a for a in rows}
    matched_rows = [by_id[uid] for uid in parsed_ids if uid in by_id]
    missing_ids = [str(uid) for uid in parsed_ids if uid not in by_id]
    if not matched_rows:
        return {"error": "no matching assets found"}

    tx_counts_result = await session.execute(
        select(AssetTransaction.asset_id, func.count())
        .where(
            AssetTransaction.asset_id.in_([a.id for a in matched_rows]),
            AssetTransaction.workspace_id == ws_id,
        )
        .group_by(AssetTransaction.asset_id)
    )
    tx_counts = {aid: int(cnt) for aid, cnt in tx_counts_result.all()}

    for asset in matched_rows:
        refusal = _manual_asset_refusal(asset, tx_counts.get(asset.id, 0))
        if refusal:
            return {"error": f"{asset.name}: {refusal}"}

    target_state = bool(is_archived)
    can_apply = _can_apply(ctx, apply)
    to_change = [a for a in matched_rows if bool(a.is_archived) != target_state]
    if not to_change and not can_apply:
        return {"error": "all selected assets already have that archive state"}

    affected = [
        {
            "id": str(a.id),
            "name": a.name,
            "type": a.type,
            "currency": a.currency,
            "is_archived": bool(a.is_archived),
        }
        for a in to_change
    ]
    matched_ids = [str(a.id) for a in matched_rows]
    preview = {
        "kind": "archive_assets",
        "is_archived": target_state,
        "asset_ids": matched_ids,
        "affected_count": len(affected),
        "affected": affected,
        "missing_ids": missing_ids,
        "apply_endpoint": "POST /api/assets/archive",
    }

    if can_apply:
        try:
            updated_count, apply_missing_ids = await asset_service.set_assets_archived(
                session,
                ws_id,
                [a.id for a in matched_rows],
                is_archived=target_state,
            )
        except ValueError as exc:
            await session.rollback()
            return {**preview, "error": str(exc)}
        if apply_missing_ids:
            all_missing = list(
                dict.fromkeys([*missing_ids, *(str(uid) for uid in apply_missing_ids)])
            )
            return {
                **preview,
                "missing_ids": all_missing,
                "updated_count": updated_count,
                "error": "one or more target assets no longer exist",
            }
        return {**preview, "applied": True, "updated_count": updated_count}

    return preview


async def _plan_from_lots(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    asset: Asset,
    *,
    lots: list[dict[str, Any]] | None,
    description_prefix: str | None,
    ticker: str | None,
    overwrite_purchase_fields: bool,
    replace_valuations: bool,
) -> dict[str, Any]:
    """Turn lots into the explicit fields of a backfill, or an ``error``."""
    if lots is None:
        if not description_prefix or not description_prefix.strip():
            return {"error": "description_prefix cannot be blank"}
        found = await lots_from_transactions(session, workspace_id, description_prefix)
        if not found:
            return {"error": "no debit transactions match description_prefix"}
    else:
        if not lots:
            return {"error": "lots must not be empty"}
        found = []
        for index, entry in enumerate(lots):
            try:
                lot_ticker = str(entry["ticker"]).strip()
                lot_date = parse_date(entry["date"])
                if isinstance(entry["amount"], bool):
                    raise ValueError("amount must be a number")
                amount = _finite_decimal(float(entry["amount"]), "amount", allow_zero=False)
                bounded_money(amount, "amount")
            except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
                return {"error": f"lot {index}: needs ticker, date and a positive amount ({exc})"}
            if not lot_ticker or lot_date is None:
                return {"error": f"lot {index}: ticker and date are required"}
            found.append(PurchaseLot(lot_ticker, lot_date, amount))

    wanted = ticker_key(ticker or asset.name)
    matched = [lot for lot in found if ticker_key(lot.ticker) == wanted]
    other_tickers = sorted({lot.ticker for lot in found if ticker_key(lot.ticker) != wanted})
    if not matched:
        return {
            "error": "no lot matches this asset; pass ticker to say which one is it",
            "other_tickers": other_tickers,
        }
    foreign = sorted(
        {lot.currency for lot in matched if lot.currency}
        - {lot.currency for lot in matched if same_currency(lot.currency, asset.currency)}
    )
    if foreign:
        return {
            "error": f"transactions in {', '.join(foreign)} cannot be added to a "
            f"{asset.currency} asset; pass lots in {asset.currency}"
        }
    if any(lot.date > app_today() for lot in matched):
        return {"error": "lot dates cannot be in the future"}
    if asset.sell_date is not None and any(lot.date > asset.sell_date for lot in matched):
        return {"error": "lot dates cannot be after sell_date"}

    pairs = [(lot.date, lot.amount) for lot in matched]
    series = cumulative_by_date(pairs)
    stored = await session.execute(
        select(AssetValue.date, AssetValue.amount, AssetValue.source).where(
            AssetValue.asset_id == asset.id, AssetValue.workspace_id == workspace_id
        )
    )
    rows = [(day, amount, source) for day, amount, source in stored.all()]
    try:
        bounded_money(series[-1][1], "purchase_price")
        plan = plan_cost_history(
            series,
            purchase_date=asset.purchase_date,
            purchase_price=asset.purchase_price,
            stored=rows,
            overwrite_purchase_fields=overwrite_purchase_fields,
            replace_valuations=replace_valuations,
        )
    except (ValueError, ArithmeticError) as exc:
        return {"error": str(exc)}

    removed = set(plan.removed)
    return {
        "purchase_date": plan.purchase_date.isoformat(),
        "purchase_price": float(plan.purchase_price),
        "values": [{"date": d.isoformat(), "amount": float(a)} for d, a in plan.new_points],
        "lots": pairs,
        "preview": {
            "lots": [
                {"ticker": lot.ticker, "date": lot.date.isoformat(), "amount": float(lot.amount)}
                for lot in matched
            ],
            "other_tickers": other_tickers,
            # What Apply sends, so the same rules are applied to the rows of that moment.
            "lot_backfill": {
                "lots": [{"date": d.isoformat(), "amount": float(a)} for d, a in pairs],
                "overwrite_purchase_fields": overwrite_purchase_fields,
                "replace_valuations": replace_valuations,
            },
            "skipped_values": [
                {"date": d.isoformat(), "amount": float(total), "existing": float(valuation)}
                for d, total, valuation in plan.skipped
            ],
            "removed_values": [
                {"date": d.isoformat(), "amount": float(a), "source": source}
                for d, a, source in plan.removed
            ],
            "result": {
                "purchase_price": float(plan.purchase_price),
                "current_value": _current_value(
                    [
                        (d, a)
                        for d, a, s in rows
                        if (d, a, s) not in removed and s != MARKET_HISTORY_SOURCE
                    ]
                    + plan.new_points,
                    plan.purchase_price,
                ),
            },
        },
    }


def _current_value(
    rows: list[tuple[_date, Decimal]], purchase_price: Decimal | None
) -> float | None:
    """What the holding will read as worth: the newest day up to today, else its
    purchase price. None when that day holds different amounts, since rows of
    one day have no order between them."""
    days = [day for day, _ in rows if day <= app_today()]
    if not days:
        return num(purchase_price)
    newest = max(days)
    amounts = {amount for day, amount in rows if day == newest}
    return float(amounts.pop()) if len(amounts) == 1 else None


async def _cost_totals_from(
    session: AsyncSession, asset: Asset, day: _date
) -> list[dict[str, Any]]:
    """The cost totals dated on or after ``day``: what a valuation from then deletes."""
    rows = await session.execute(
        select(AssetValue.date, AssetValue.amount)
        .where(
            AssetValue.asset_id == asset.id,
            AssetValue.workspace_id == asset.workspace_id,
            AssetValue.date >= day,
            AssetValue.source == COST_SOURCE,
        )
        .order_by(AssetValue.date)
    )
    return [{"date": d.isoformat(), "amount": float(a), "source": COST_SOURCE} for d, a in rows.all()]


async def _resulting_figures(
    session: AsyncSession,
    asset: Asset,
    *,
    purchase_price: Decimal | None,
    added: list[tuple[_date, Decimal]],
) -> dict[str, float | None]:
    stored = await session.execute(
        select(AssetValue.date, AssetValue.amount, AssetValue.source).where(
            AssetValue.asset_id == asset.id,
            AssetValue.workspace_id == asset.workspace_id,
            AssetValue.source != MARKET_HISTORY_SOURCE,
        )
    )
    first_added = min((day for day, _ in added), default=None)
    kept = [
        (day, amount)
        for day, amount, source in stored.all()
        # Apply drops the cost totals its values take over from.
        if not (source == COST_SOURCE and first_added is not None and day >= first_added)
    ]
    price = asset.purchase_price if purchase_price is None else purchase_price
    return {"purchase_price": num(price), "current_value": _current_value(kept + added, price)}


@tool(
    name="propose_asset_purchase_backfill",
    description=_PROPOSAL_PREFACE
    + (
        "Build a preview for backfilling purchase metadata (purchase_date, "
        "purchase_price) and/or historical valuation snapshots (values) on a "
        "manual or growth-rule asset. Give either explicit fields, or lots "
        "[{ticker, date, amount}], or description_prefix to derive lots from "
        "debit transactions (the ticker is the first word after the prefix). "
        "Lots are matched to this asset by ticker (default: the asset name) and "
        "must be its whole purchase history: purchase_date is the first lot, "
        "purchase_price their sum, and each purchase date gets the cumulative "
        "amount invested as its value, except on or after an existing valuation "
        "(replace_valuations=true writes those too). Purchase fields that already "
        "differ need overwrite_purchase_fields=true. Call once per asset. Refuses market-priced and ledger-backed holdings, and "
        "provider-synced ones unless force=true."
    ),
    parameters={
        "type": "object",
        "properties": {
            "asset_id": {"type": "string", "format": "uuid"},
            "purchase_date": {"type": "string", "format": "date"},
            "purchase_price": {"type": "number", "minimum": 0},
            "values": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "properties": {
                        "date": {"type": "string", "format": "date"},
                        "amount": {"type": "number", "minimum": 0},
                    },
                    "required": ["date", "amount"],
                    "additionalProperties": False,
                },
            },
            "lots": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "properties": {
                        "ticker": {"type": "string", "minLength": 1},
                        "date": {"type": "string", "format": "date"},
                        "amount": {"type": "number", "exclusiveMinimum": 0},
                    },
                    "required": ["ticker", "date", "amount"],
                    "additionalProperties": False,
                },
            },
            "description_prefix": {"type": "string", "minLength": 1},
            "ticker": {
                "type": "string",
                "minLength": 1,
                "description": "Which lot ticker is this asset, when it differs from the name",
            },
            "overwrite_purchase_fields": {
                "type": "boolean",
                "default": False,
                "description": (
                    "With lots: replace a purchase_date/purchase_price that is already set"
                ),
            },
            "replace_valuations": {
                "type": "boolean",
                "default": False,
                "description": (
                    "With lots: write invested totals even where they take the place of a "
                    "valuation; ask the user first"
                ),
            },
            "force": {
                "type": "boolean",
                "default": False,
                "description": "Allow a provider-synced asset",
            },
            "apply": _APPLY_FIELD,
        },
        "required": ["asset_id"],
        "additionalProperties": False,
    },
    is_proposal=True,
    tags=["propose", "assets"],
)
async def propose_asset_purchase_backfill(
    *,
    session: AsyncSession,
    ctx: CallContext,
    asset_id: str,
    purchase_date: str | None = None,
    purchase_price: float | None = None,
    values: list[dict[str, Any]] | None = None,
    lots: list[dict[str, Any]] | None = None,
    description_prefix: str | None = None,
    ticker: str | None = None,
    overwrite_purchase_fields: bool = False,
    replace_valuations: bool = False,
    force: bool = False,
    apply: bool = False,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    try:
        aid = parse_uuid(asset_id)
    except ValueError:
        return {"error": "asset not found"}
    asset = (
        await session.execute(
            select(Asset).where(Asset.id == aid, Asset.workspace_id == ws_id)
        )
    ).scalar_one_or_none()
    if asset is None:
        return {"error": "asset not found"}

    force = parse_bool(force, field="force", default=False)
    overwrite_purchase_fields = parse_bool(
        overwrite_purchase_fields, field="overwrite_purchase_fields", default=False
    )
    replace_valuations = parse_bool(replace_valuations, field="replace_valuations", default=False)
    tx_count = await _asset_tx_count(session, asset.id, ws_id)
    refusal = _manual_asset_refusal(asset, tx_count, allow_synced=force)
    if refusal:
        return {"error": refusal}
    synced = asset.connection_id is not None or asset.source != "manual"

    from_lots = lots is not None or description_prefix is not None
    explicit = purchase_date is not None or purchase_price is not None or values is not None
    if lots is not None and description_prefix is not None:
        return {"error": "pass either lots or description_prefix, not both"}
    if from_lots and explicit:
        return {
            "error": "lots and description_prefix cannot be combined with "
            "purchase_date, purchase_price, or values"
        }
    if not from_lots and (ticker is not None or overwrite_purchase_fields or replace_valuations):
        return {
            "error": "ticker, overwrite_purchase_fields and replace_valuations apply only "
            "with lots or description_prefix"
        }
    if not from_lots and not explicit:
        return {
            "error": "provide lots, description_prefix, or at least one of "
            "purchase_date, purchase_price, or values"
        }

    lot_preview: dict[str, Any] = {}
    lot_series: list[tuple[_date, Decimal]] | None = None
    if from_lots:
        planned = await _plan_from_lots(
            session,
            ws_id,
            asset,
            lots=lots,
            description_prefix=description_prefix,
            ticker=ticker,
            overwrite_purchase_fields=overwrite_purchase_fields,
            replace_valuations=replace_valuations,
        )
        if "error" in planned:
            return planned
        purchase_date = planned["purchase_date"]
        purchase_price = planned["purchase_price"]
        values = planned["values"] or None
        lot_series = planned["lots"]
        lot_preview = planned["preview"]

    parsed_purchase_date: _date | None = None
    if purchase_date is not None:
        try:
            parsed_purchase_date = parse_date(purchase_date)
        except ValueError:
            return {"error": f"invalid purchase_date {purchase_date!r}; use YYYY-MM-DD"}
        if parsed_purchase_date is None:
            return {"error": "purchase_date cannot be empty"}
        if asset.sell_date is not None and parsed_purchase_date > asset.sell_date:
            return {"error": "purchase_date cannot be after sell_date"}

    dec_purchase_price: Decimal | None = None
    if purchase_price is not None:
        try:
            dec_purchase_price = _finite_decimal(
                purchase_price, "purchase_price", allow_zero=True
            )
            dec_purchase_price = bounded_money(
                dec_purchase_price, "purchase_price", allow_zero=True
            )
        except (ValueError, ArithmeticError) as exc:
            return {"error": str(exc)}

    parsed_values: list[tuple[_date, Decimal]] = []
    if values is not None:
        if not values:
            return {"error": "values must not be empty"}
        seen_dates: set[_date] = set()
        for entry in values:
            if not isinstance(entry, dict):
                return {"error": "each entry in values must be an object with date and amount"}
            raw_dt = entry.get("date")
            raw_amt = entry.get("amount")
            if raw_dt is None or raw_amt is None:
                return {"error": "each value entry requires date and amount"}
            try:
                dt = parse_date(raw_dt)
            except ValueError:
                return {"error": f"invalid value date {raw_dt!r}; use YYYY-MM-DD"}
            if dt is None:
                return {"error": "value date cannot be empty"}
            if dt in seen_dates:
                return {"error": f"duplicate value date: {dt.isoformat()}"}
            seen_dates.add(dt)
            if isinstance(raw_amt, bool):
                return {"error": "amount must be a number"}
            try:
                amt = _finite_decimal(float(raw_amt), "amount", allow_zero=True)
                bounded_asset_value(amt, "amount")
            except (ValueError, TypeError, ArithmeticError) as exc:
                return {"error": str(exc)}
            parsed_values.append((dt, amt))

    changes: dict[str, Any] = {}
    if parsed_purchase_date is not None and parsed_purchase_date != asset.purchase_date:
        changes["purchase_date"] = parsed_purchase_date.isoformat()
    if dec_purchase_price is not None and dec_purchase_price != asset.purchase_price:
        changes["purchase_price"] = float(dec_purchase_price)

    if not changes and not parsed_values and not lot_preview.get("removed_values"):
        return {"error": "no changes provided", **lot_preview}

    values_preview = [
        {"date": dt.isoformat(), "amount": float(amt)} for dt, amt in parsed_values
    ]
    # Lot plans list their own deletions.
    taken_over = (
        await _cost_totals_from(session, asset, min(d for d, _ in parsed_values))
        if parsed_values and not from_lots
        else []
    )
    preview = {
        "kind": "asset_purchase_backfill",
        "target": await _asset_snapshot(session, asset),
        "changes": changes,
        "values": values_preview,
        **lot_preview,
        **({"removed_values": taken_over} if taken_over else {}),
        **(
            {}
            if from_lots
            else {
                "result": await _resulting_figures(
                    session,
                    asset,
                    purchase_price=dec_purchase_price,
                    added=parsed_values,
                )
            }
        ),
        **(
            {
                "force": True,
                "warnings": [
                    "provider-synced asset: the next sync may overwrite its purchase fields"
                ],
            }
            if synced
            else {}
        ),
        "apply_endpoint": f"POST /api/assets/{asset.id}/backfill",
    }

    if _can_apply(ctx, apply):
        try:
            res = await asset_service.backfill_asset_purchase_history(
                session,
                asset.id,
                ws_id,
                ctx.user_id,
                purchase_date=(
                    parsed_purchase_date
                    if not from_lots and "purchase_date" in changes
                    else None
                ),
                purchase_price=(
                    dec_purchase_price
                    if not from_lots and "purchase_price" in changes
                    else None
                ),
                values=[] if from_lots else parsed_values,
                force=force,
                lots=lot_series,
                overwrite_purchase_fields=overwrite_purchase_fields,
                replace_valuations=replace_valuations,
            )
        except ValueError as exc:
            await session.rollback()
            return {**preview, "error": str(exc)}
        if res is None:
            return {**preview, "error": "asset not found"}
        updated_read, created_count = res
        return {
            **preview,
            "applied": True,
            "id": str(updated_read.id),
            "values_created": created_count,
        }

    return preview
