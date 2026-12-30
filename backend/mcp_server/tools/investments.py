"""Investments for external clients: trades and payouts recorded in the ledger,
and the income the holdings paid.

Everything here is bookkeeping of what already happened at a broker or a bank.
Nothing places an order or moves money. Reading holdings and trades is in
`lifecycle.py`.
"""

from __future__ import annotations

import uuid
from datetime import date as date_type
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, get_args

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.core.money import MAX_MONEY_AMOUNT
from app.models.account import Account
from app.models.asset import Asset
from app.models.asset_income import AssetIncome
from app.models.asset_transaction import AssetTransaction
from app.models.transaction import Transaction
from app.providers.market_price import MarketPriceRateLimitedError, get_market_price_provider
from app.schemas.asset import AssetBuyCreate, AssetTransactionCreate
from app.schemas.asset_income import (
    AssetIncomeCreate,
    AssetIncomeLinkInput,
    AssetIncomeRead,
    IncomeType,
    TransactionAssetLinksRead,
)
from app.services import (
    asset_income_service,
    asset_income_summary_service,
    asset_transaction_service,
    transaction_service,
)
from app.services.asset_group_service import ensure_group_in_workspace
from app.services.bookkeeping_sources import BOOKKEEPING_SOURCES
from mcp_server.auth import CallContext
from mcp_server.registry import ToolInputError, tool
from mcp_server.tools._helpers import (
    num,
    parse_bool,
    parse_date,
    parse_money,
    parse_uuid,
    parse_uuid_list,
    resolve_workspace_id,
)
from mcp_server.tools.proposals import _APPLY_FIELD, _PROPOSAL_PREFACE, _can_apply

_KINDS = ("buy", "sell", "split")
_INCOME_TYPES = get_args(IncomeType)
_TRADE_NOTES_MAX = 500
_INCOME_NOTES_MAX = 2000
# An order is remembered by the day it was made or the day it settled.
_REPEAT_DAYS = 3
# A bank may post a payout some days off the date the company announced.
_MATCH_DAYS = 10

_INCOME_TYPE_FIELD = {
    "type": "string",
    "enum": list(_INCOME_TYPES),
    "description": (
        "interest_on_equity is Brazil's JCP; distribution is what funds and REITs/FIIs pay; "
        "return_of_capital gives back part of the cost and is not counted as income"
    ),
}


def _positive(value: Any, field: str, *, zero: bool = False) -> Decimal:
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise ToolInputError(f"{field} must be a number") from exc
    if isinstance(value, bool) or not number.is_finite():
        raise ToolInputError(f"{field} must be a number")
    if number < 0 or (number == 0 and not zero):
        raise ToolInputError(f"{field} must be greater than zero")
    if number > MAX_MONEY_AMOUNT:
        raise ToolInputError(f"{field} is too large")
    return number


def _tax(value: Any, field: str) -> Decimal:
    amount = parse_money(value or 0, field=field, signed=True)
    if amount < 0:
        raise ToolInputError(f"{field} cannot be negative")
    return amount


def _notes(notes: str | None, limit: int) -> str | None:
    if notes and len(notes) > limit:
        raise ToolInputError(f"notes must be at most {limit} characters")
    return notes or None


def _message(exc: Exception) -> str:
    if isinstance(exc, HTTPException):
        return str(exc.detail)
    if isinstance(exc, MarketPriceRateLimitedError):
        return "the market data provider is limiting requests; try again in a minute"
    return str(exc)


async def _holding(session: AsyncSession, asset_id: Any, ws_id: uuid.UUID) -> Asset | None:
    wanted = parse_uuid(asset_id)
    if wanted is None:
        return None
    return await session.scalar(
        select(Asset).where(Asset.id == wanted, Asset.workspace_id == ws_id)
    )


def _asset_ref(asset: Asset) -> dict[str, Any]:
    return {
        "id": str(asset.id),
        "name": asset.display_label,
        "ticker": asset.ticker,
        "currency": asset.currency,
        "group_id": str(asset.group_id) if asset.group_id else None,
        "is_synced": asset.connection_id is not None,
    }


# --- Trades ------------------------------------------------------------------


def _position(ledger: list[AssetTransaction]) -> dict[str, Any]:
    position = asset_transaction_service._recompute(ledger)
    cent = Decimal("0.01")
    average = position["average_price"]
    return {
        "units": num(position["units"]),
        "average_price": num(average.quantize(Decimal("0.000001"))) if average else None,
        "cost_basis": num(position["cost_basis"].quantize(cent)),
        "realized_gain": num(position["realized_gain"].quantize(cent)),
    }


def _same_trades(ledger: list[AssetTransaction], new: AssetTransaction) -> list[dict[str, Any]]:
    def same(tx: AssetTransaction) -> bool:
        if tx.kind != new.kind or abs((tx.date - new.date).days) > _REPEAT_DAYS:
            return False
        if new.kind == "split":
            return (tx.old_units, tx.new_units) == (new.old_units, new.new_units)
        return tx.quantity == new.quantity and tx.price == new.price

    return [
        {
            "id": str(tx.id),
            "date": tx.date.isoformat(),
            "quantity": num(tx.quantity),
            "price": num(tx.price),
            "source": tx.source,
        }
        for tx in ledger
        if same(tx)
    ]


@tool(
    name="propose_record_asset_trade",
    description=_PROPOSAL_PREFACE
    + (
        "Record a buy, a sell or a stock split that ALREADY happened, in the ledger of an "
        "investment. It never places an order, and it does not change the cash of any "
        "account. Find the holding with list_assets and pass its `asset_id`. For a first buy "
        "of something the user does not hold, pass `ticker` instead, in Yahoo Finance form "
        "(PETR4.SA, MSFT, BTC-USD): the holding is created with its market price.\n\n"
        "`price` is per unit, in the holding's own currency; pass `currency` when the user "
        "states one, and it is refused if it differs. A split has no quantity or price: "
        "`old_units` became `new_units` (2-for-1 is 1 -> 2). `position_before` and "
        "`position_after` show the units, average price and realized gain. Always tell the "
        "user about a `warning`. `possible_duplicates` lists equal trades around that date; "
        "only with the user's word that this is another one, pass `allow_duplicate=true`. "
        "Holdings synced from a bank connection cannot take trades by hand."
    ),
    parameters={
        "type": "object",
        "properties": {
            "kind": {"type": "string", "enum": list(_KINDS)},
            "asset_id": {"type": "string", "format": "uuid"},
            "ticker": {
                "type": "string",
                "maxLength": 32,
                "description": "Only for a buy, instead of asset_id",
            },
            "group_id": {
                "type": "string",
                "format": "uuid",
                "description": "With ticker: the wallet the holding is in or goes to",
            },
            "date": {"type": "string", "format": "date"},
            "quantity": {"type": "number", "exclusiveMinimum": 0},
            "price": {"type": "number", "minimum": 0, "description": "Per unit"},
            "fee": {"type": "number", "minimum": 0, "default": 0},
            "currency": {"type": "string", "description": "Currency the price was stated in"},
            "old_units": {"type": "integer", "minimum": 1},
            "new_units": {"type": "integer", "minimum": 1},
            "notes": {"type": "string", "maxLength": _TRADE_NOTES_MAX},
            "allow_duplicate": {"type": "boolean", "default": False},
            "apply": _APPLY_FIELD,
        },
        "required": ["kind", "date"],
        "additionalProperties": False,
    },
    is_proposal=True,
    external_only=True,
    tags=["propose", "assets"],
)
async def propose_record_asset_trade(
    *,
    session: AsyncSession,
    ctx: CallContext,
    kind: str,
    date: str,
    asset_id: str | None = None,
    ticker: str | None = None,
    group_id: str | None = None,
    quantity: float | None = None,
    price: float | None = None,
    fee: float | None = None,
    currency: str | None = None,
    old_units: int | None = None,
    new_units: int | None = None,
    notes: str | None = None,
    allow_duplicate: bool = False,
    apply: bool = False,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    if kind not in _KINDS:
        raise ToolInputError("kind must be buy, sell or split")
    symbol = (ticker or "").strip().upper()
    if bool(asset_id) == bool(symbol):
        return {"error": "pass either asset_id or ticker"}
    if symbol and kind != "buy":
        return {"error": "ticker is only for a buy; pass the holding's asset_id"}
    day = parse_date(date)
    if day is None:
        return {"error": "date is required"}
    if day > app_today():
        return {"error": "record a trade once it has happened: the date is in the future"}
    is_split = kind == "split"
    if not is_split and (quantity is None or price is None):
        return {"error": "quantity and price are required for a buy or a sell"}
    entry = AssetTransactionCreate(
        kind=kind,
        quantity=None if quantity is None else _positive(quantity, "quantity"),
        price=None if price is None else _positive(price, "price", zero=True),
        fee=_tax(fee, "fee"),
        date=day,
        notes=_notes(notes, _TRADE_NOTES_MAX),
        old_units=old_units,
        new_units=new_units,
    )

    asset: Asset | None = None
    new_holding: dict[str, Any] | None = None
    wallet = parse_uuid(group_id)
    try:
        if symbol:
            await ensure_group_in_workspace(session, wallet, ws_id)
            held = list(
                await session.scalars(
                    asset_transaction_service.holdings_of_ticker(ws_id, symbol).order_by(Asset.id)
                )
            )
            if wallet is not None:
                asset = asset_transaction_service._holding_to_buy_into(
                    [a for a in held if a.group_id == wallet], symbol
                )
            elif len(held) == 1 and held[0].connection_id is None:
                asset = held[0]
            elif held:
                # Without a wallet the buy would open one more holding next to these.
                return {
                    "error": (
                        f"the user already holds {symbol}: ask which holding this is and pass its "
                        "asset_id, or group_id for a new one in another wallet"
                    ),
                    "existing_holdings": [_asset_ref(a) for a in held],
                }
        else:
            asset = await _holding(session, asset_id, ws_id)
            if asset is None:
                return {"error": "asset not found in this workspace"}

        if asset is None:
            quote = await get_market_price_provider().get_quote(symbol)
            if quote is None:
                return {"error": f"no market price found for {symbol}; check the ticker"}
            asset_ref = {
                "name": quote.name or symbol,
                "ticker": symbol,
                "currency": quote.currency,
                "market_price": num(quote.price),
            }
            new_holding = asset_ref
            target = Asset(
                valuation_method="market_price",
                currency=quote.currency,
                last_price=Decimal(str(quote.price)),
            )
            ledger: list[AssetTransaction] = []
        else:
            asset_ref, target = _asset_ref(asset), asset
            ledger = await asset_transaction_service._load_txs(session, asset.id)
            if asset.is_archived:
                return {"error": "this holding is archived; restore it in Securo first"}
            if asset.valuation_method != "market_price" and not ledger:
                # Its value is typed in; a first trade would replace units and cost.
                return {"error": "this asset is not tracked by trades; use propose_update_asset"}
        if currency and currency.strip().upper() != target.currency.upper():
            return {
                "error": (
                    f"this holding is in {target.currency}: ask for the price per unit in "
                    f"{target.currency}"
                )
            }
        new_tx = asset_transaction_service.build_entry(target, ws_id, ledger, entry)
    except (HTTPException, MarketPriceRateLimitedError) as exc:
        return {"error": _message(exc)}

    recorded = asset_transaction_service._recompute(ledger)["units"]
    before = _position(ledger)
    if asset is not None:
        before["units"] = num(asset.units)
    trade: dict[str, Any] = {"kind": kind, "date": day.isoformat(), "notes": entry.notes}
    if is_split:
        trade |= {"old_units": old_units, "new_units": new_units}
    else:
        gross = new_tx.quantity * new_tx.price
        trade |= {
            "quantity": num(new_tx.quantity),
            "price": num(new_tx.price),
            "fee": num(new_tx.fee),
            "total": num(
                (gross + new_tx.fee if kind == "buy" else gross - new_tx.fee).quantize(
                    Decimal("0.01")
                )
            ),
        }
    repeats = _same_trades(ledger, new_tx)
    preview: dict[str, Any] = {
        "kind": "record_asset_trade",
        "asset": asset_ref,
        "creates_holding": new_holding is not None,
        "trade": trade,
        "position_before": before,
        "position_after": _position([*ledger, new_tx]),
        "possible_duplicates": repeats,
        "apply_endpoint": (
            f"POST /api/assets/{asset.id}/transactions" if asset else "POST /api/assets/buy"
        ),
    }
    if asset is not None and Decimal(str(asset.units or 0)) != recorded and not ledger:
        preview["warning"] = (
            f"This holding shows {num(asset.units)} units that no trade accounts for. From the "
            "first trade on, only recorded trades count, so those units are replaced by "
            "position_after. Record the original purchase first, with its real date and price"
        )
    if not _can_apply(ctx, apply):
        return preview
    if repeats and not parse_bool(allow_duplicate, field="allow_duplicate", default=False):
        return {
            **preview,
            "error": (
                "not saved: an equal trade is already recorded. Ask the user, and pass "
                "allow_duplicate=true only if this is another one"
            ),
        }
    try:
        if asset is not None:
            saved = await asset_transaction_service.add_transaction(session, asset.id, ws_id, entry)
        else:
            assert new_tx.quantity is not None and new_tx.price is not None
            saved = await asset_transaction_service.buy_into_holding(
                session,
                ws_id,
                ctx.user_id,
                AssetBuyCreate(
                    ticker=symbol,
                    quantity=new_tx.quantity,
                    price=new_tx.price,
                    fee=new_tx.fee,
                    date=day,
                    group_id=wallet,
                    notes=entry.notes,
                ),
            )
    except (HTTPException, MarketPriceRateLimitedError) as exc:
        await session.rollback()
        return {**preview, "error": _message(exc)}
    if saved is None:
        return {**preview, "error": "asset not found in this workspace"}
    return {**preview, "applied": True, "asset_id": str(saved.id)}


# --- Dividends and other payouts ----------------------------------------------


async def _payouts_like(
    session: AsyncSession,
    asset_id: uuid.UUID,
    ws_id: uuid.UUID,
    amounts: set[Decimal],
    day: date_type,
    *,
    typed_only: bool = False,
) -> list[dict[str, Any]]:
    """The holding's payouts of one of these amounts, gross or net, around `day`."""
    listed = await asset_income_service.list_for_asset(session, ws_id, asset_id)
    return [
        _payout(item)
        for item in listed.items
        if amounts & {item.amount, item.net_amount}
        and abs((item.date - day).days) <= _MATCH_DAYS
        and not (typed_only and item.cash_transaction_id)
    ]


def _payout(read: AssetIncomeRead) -> dict[str, Any]:
    return {
        "id": str(read.id),
        "income_type": read.income_type,
        "gross": num(read.amount),
        "tax_withheld": num(read.tax_withheld),
        "net": num(read.net_amount),
        "currency": read.currency,
        "date": read.date.isoformat(),
        "is_received": read.is_received,
        "linked_transaction_id": (
            str(read.cash_transaction_id) if read.cash_transaction_id else None
        ),
    }


@tool(
    name="propose_record_asset_income",
    description=_PROPOSAL_PREFACE
    + (
        "Record a dividend, interest or other payout of an investment whose money is NOT in "
        "any account in Securo. When the money did arrive in an account, use "
        "propose_link_asset_income on that credit instead: `matching_transactions` lists "
        "credits that look like this payout. `amount` is gross, before tax, in the holding's "
        "currency, and `tax_withheld` the tax taken from it. It changes no account balance "
        "and no units. `possible_duplicates` lists payouts already on the holding. Pass "
        "`allow_duplicate=true` only when the user says this is a different one."
    ),
    parameters={
        "type": "object",
        "properties": {
            "asset_id": {"type": "string", "format": "uuid"},
            "income_type": _INCOME_TYPE_FIELD,
            "amount": {"type": "number", "exclusiveMinimum": 0, "description": "Gross"},
            "tax_withheld": {"type": "number", "minimum": 0, "default": 0},
            "date": {"type": "string", "format": "date", "description": "Day it was paid"},
            "ex_date": {"type": "string", "format": "date"},
            "currency": {"type": "string", "description": "Currency the amount was stated in"},
            "notes": {"type": "string", "maxLength": _INCOME_NOTES_MAX},
            "allow_duplicate": {"type": "boolean", "default": False},
            "apply": _APPLY_FIELD,
        },
        "required": ["asset_id", "income_type", "amount", "date"],
        "additionalProperties": False,
    },
    is_proposal=True,
    external_only=True,
    tags=["propose", "assets"],
)
async def propose_record_asset_income(
    *,
    session: AsyncSession,
    ctx: CallContext,
    asset_id: str,
    income_type: IncomeType,
    amount: float,
    date: str,
    tax_withheld: float | None = None,
    ex_date: str | None = None,
    currency: str | None = None,
    notes: str | None = None,
    allow_duplicate: bool = False,
    apply: bool = False,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    if income_type not in _INCOME_TYPES:
        raise ToolInputError(f"income_type must be one of: {', '.join(_INCOME_TYPES)}")
    gross = parse_money(amount, field="amount")
    tax = _tax(tax_withheld, "tax_withheld")
    day = parse_date(date)
    if day is None:
        return {"error": "date is required"}
    asset = await _holding(session, asset_id, ws_id)
    if asset is None:
        return {"error": "asset not found in this workspace"}

    repeats = await _payouts_like(session, asset.id, ws_id, {gross}, day)
    linked = select(AssetIncome.id).where(AssetIncome.cash_transaction_id == Transaction.id)
    credits = await session.execute(
        select(Transaction, Account)
        .join(Account, Account.id == Transaction.account_id)
        .where(
            Transaction.workspace_id == ws_id,
            Transaction.type == "credit",
            Transaction.currency == asset.currency,
            or_(Transaction.amount == gross, Transaction.amount == gross - tax),
            Transaction.date >= day - timedelta(days=_MATCH_DAYS),
            Transaction.date <= day + timedelta(days=_MATCH_DAYS),
            Transaction.source.not_in(BOOKKEEPING_SOURCES),
            Transaction.transfer_pair_id.is_(None),
            Transaction.is_ignored.is_(False),
            ~linked.exists(),
        )
        .order_by(Transaction.date.desc())
        .limit(10)
    )
    base: dict[str, Any] = {
        "kind": "record_asset_income",
        "asset": _asset_ref(asset),
        "matching_transactions": [
            {
                "id": str(tx.id),
                "description": tx.description,
                "date": tx.date.isoformat(),
                "amount": num(tx.amount),
                "currency": tx.currency,
                "account_name": account.shown_name,
            }
            for tx, account in credits
        ],
        "possible_duplicates": repeats,
        "apply_endpoint": f"POST /api/assets/{asset.id}/incomes",
    }
    applying = _can_apply(ctx, apply)
    # Run for real inside a savepoint: a preview passes the save's own checks and
    # is then taken back.
    savepoint = await session.begin_nested()
    try:
        saved = await asset_income_service.create(
            session,
            ws_id,
            asset.id,
            AssetIncomeCreate(
                income_type=income_type,
                amount=gross,
                tax_withheld=tax,
                date=day,
                ex_date=parse_date(ex_date),
                notes=_notes(notes, _INCOME_NOTES_MAX),
                currency=currency.strip().upper() if currency else None,
            ),
        )
        payout = _payout(saved)
    except (ValueError, LookupError) as exc:
        await savepoint.rollback()
        return {**base, "error": _message(exc)}
    payout_id = payout.pop("id")
    preview = {**base, "payout": payout}
    blocked = (repeats or base["matching_transactions"]) and not parse_bool(
        allow_duplicate, field="allow_duplicate", default=False
    )
    if not applying or blocked:
        await savepoint.rollback()
        if not applying:
            return preview
        return {
            **preview,
            "error": (
                "not saved: this payout may already be in Securo. Ask the user, then link the "
                "matching credit with propose_link_asset_income, or pass allow_duplicate=true if "
                "it is a different payout"
            ),
        }
    await savepoint.commit()
    await session.commit()
    return {**preview, "applied": True, "id": payout_id}


def _links(read: TransactionAssetLinksRead) -> list[dict[str, Any]]:
    return [
        {
            "asset_id": str(link.asset_id),
            "asset_name": link.asset_name,
            "income_type": link.income_type,
            "part_of_credit": num(link.cash_amount),
            "credit_currency": read.currency,
            "gross": num(link.amount),
            "tax_withheld": num(link.tax_withheld),
            "net": num(link.net_amount),
            "currency": link.currency,
        }
        for link in read.links
    ]


@tool(
    name="propose_link_asset_income",
    description=_PROPOSAL_PREFACE
    + (
        "Say that a credit already in an account is a dividend, interest or other payout of "
        "one or more investments. Find the credit with list_transactions and the holdings "
        "with list_assets. The credit itself does not change, so nothing is counted twice. "
        "One deposit can pay for several holdings: give each its `amount`, in the credit's "
        "currency; with a single link it defaults to what is left of the credit. "
        "`tax_withheld` is in the holding's currency. `basis` is 'net' when the tax was taken "
        "before the money arrived (the usual case) and 'gross' when the broker charged it "
        "separately. Links the credit already has are kept; list a holding again to change "
        "its link, or in `unlink` to remove it. `possible_duplicates` lists payouts typed "
        "into the holding that look like this one: both would count, so the user should "
        "delete the typed one in Securo first."
    ),
    parameters={
        "type": "object",
        "properties": {
            "transaction_id": {
                "type": "string",
                "format": "uuid",
                "description": "The credit that arrived",
            },
            "links": {
                "type": "array",
                "maxItems": 50,
                "items": {
                    "type": "object",
                    "properties": {
                        "asset_id": {"type": "string", "format": "uuid"},
                        "income_type": _INCOME_TYPE_FIELD,
                        "amount": {"type": "number", "exclusiveMinimum": 0},
                        "tax_withheld": {"type": "number", "minimum": 0, "default": 0},
                        "basis": {"type": "string", "enum": ["net", "gross"], "default": "net"},
                        "converted_amount": {
                            "type": "number",
                            "exclusiveMinimum": 0,
                            "description": (
                                "Only when the holding is in another currency: the broker's own "
                                "figure for this part in it. Defaults to the day's exchange rate"
                            ),
                        },
                        "ex_date": {"type": "string", "format": "date"},
                    },
                    "required": ["asset_id", "income_type"],
                    "additionalProperties": False,
                },
            },
            "unlink": {
                "type": "array",
                "maxItems": 50,
                "items": {"type": "string", "format": "uuid"},
                "description": "Holdings this credit no longer pays for",
            },
            "allow_duplicate": {"type": "boolean", "default": False},
            "apply": _APPLY_FIELD,
        },
        "required": ["transaction_id"],
        "additionalProperties": False,
    },
    is_proposal=True,
    external_only=True,
    tags=["propose", "assets"],
)
async def propose_link_asset_income(
    *,
    session: AsyncSession,
    ctx: CallContext,
    transaction_id: str,
    links: list[dict[str, Any]] | None = None,
    unlink: list[str] | None = None,
    allow_duplicate: bool = False,
    apply: bool = False,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    applying = _can_apply(ctx, apply)
    removed = parse_uuid_list(unlink) or []
    if not links and not removed:
        return {"error": "pass links to add or unlink to remove"}
    tx_id = parse_uuid(transaction_id)
    # Held until the commit, as the route does: two saves of one credit queue.
    tx = (
        await transaction_service.get_transaction(session, tx_id, ws_id, for_update=applying)
        if tx_id
        else None
    )
    if tx is None:
        return {"error": "transaction not found in this workspace"}
    before = await asset_income_service.get_links(session, tx)
    # A kept link goes back as it is recorded, so its conversion never moves.
    wanted = {
        link.asset_id: AssetIncomeLinkInput(
            asset_id=link.asset_id,
            income_type=link.income_type,
            cash_amount=link.cash_amount,
            tax_withheld=link.tax_withheld,
            ex_date=link.ex_date,
            cash_basis=link.cash_basis,
        )
        for link in before.links
    }
    for holding_id in removed:
        if wanted.pop(holding_id, None) is None:
            return {"error": f"{holding_id} is not linked to this credit"}

    named: set[uuid.UUID] = set(removed)
    fresh: list[tuple[uuid.UUID, dict[str, Any]]] = []
    for link in links or []:
        holding_id = parse_uuid(link.get("asset_id"))
        if holding_id is None or holding_id in named:
            return {"error": "each link needs an asset_id and a holding can appear only once"}
        named.add(holding_id)
        if await _holding(session, holding_id, ws_id) is None:
            return {"error": f"asset {holding_id} not found in this workspace"}
        wanted.pop(holding_id, None)
        fresh.append((holding_id, link))
    left = before.amount - sum((item.cash_amount or Decimal("0") for item in wanted.values()), Decimal("0"))
    for holding_id, link in fresh:
        if link.get("amount") is not None:
            part = parse_money(link["amount"], field="links.amount")
        elif len(fresh) > 1:
            return {"error": "with several holdings, give each link its amount of the credit"}
        elif left <= 0:
            return {"error": "nothing is left of this credit to link"}
        else:
            part = left
        converted = link.get("converted_amount")
        try:
            wanted[holding_id] = AssetIncomeLinkInput(
                asset_id=holding_id,
                income_type=link["income_type"],
                cash_amount=part,
                tax_withheld=_tax(link.get("tax_withheld"), "tax_withheld"),
                ex_date=parse_date(link.get("ex_date")),
                cash_basis=link.get("basis") or "net",
                converted_part=(
                    None
                    if converted is None
                    else parse_money(converted, field="converted_amount")
                ),
            )
        except (ValidationError, KeyError) as exc:
            raise ToolInputError(
                f"income_type must be one of: {', '.join(_INCOME_TYPES)}; basis net or gross"
            ) from exc

    base: dict[str, Any] = {
        "kind": "link_asset_income",
        "transaction": {
            "id": str(tx.id),
            "description": tx.description,
            "date": tx.date.isoformat(),
            "amount": num(tx.amount),
            "currency": tx.currency,
        },
        "previous_links": _links(before),
        "apply_endpoint": f"PUT /api/assets/income-links/{tx.id}",
    }
    day = tx.date
    savepoint = await session.begin_nested()
    try:
        await asset_income_service.replace_links(
            session, ws_id, tx, list(wanted.values()), version=before.version
        )
        after = await asset_income_service.get_links(session, tx)
        repeats = []
        for link_read in after.links:
            if link_read.asset_id in named:
                repeats += await _payouts_like(
                    session,
                    link_read.asset_id,
                    ws_id,
                    {link_read.amount, link_read.net_amount},
                    day,
                    typed_only=True,
                )
    except (ValueError, LookupError) as exc:
        await savepoint.rollback()
        return {**base, "error": _message(exc)}
    preview = {
        **base,
        "links": _links(after),
        "left_of_credit": num(after.unallocated),
        "possible_duplicates": repeats,
    }
    blocked = repeats and not parse_bool(allow_duplicate, field="allow_duplicate", default=False)
    if not applying or blocked:
        await savepoint.rollback()
        if not applying:
            return preview
        return {
            **preview,
            "error": (
                "not saved: the holding has a typed payout like this one, and both would count. "
                "Ask the user to delete it in Securo, or pass allow_duplicate=true if it is a "
                "different payout"
            ),
        }
    await savepoint.commit()
    await session.commit()
    return {**preview, "applied": True}


@tool(
    name="get_asset_income_summary",
    description=(
        "What the user's investments paid them (dividends, interest, distributions), by "
        "month, by type and by holding, in the user's primary currency. Use for 'how much "
        "did I get in dividends this year?' or 'which holding pays me the most?'. Counts "
        "only money already received, by the day it was paid; a return of capital is left "
        "out. `net` is after the `tax_withheld`. `months` lists only months with income. "
        "Payouts in `unconverted_currencies` had no exchange rate and are in no figure here: "
        "say so. For gains on price use list_assets or get_portfolio_performance."
    ),
    parameters={
        "type": "object",
        "properties": {
            "start_date": {
                "type": "string",
                "format": "date",
                "description": "Count from this day on. Leave out for everything",
            },
            "asset_group_ids": {
                "type": "array",
                "items": {"type": "string", "format": "uuid"},
                "description": "Only holdings in these wallets",
            },
        },
        "additionalProperties": False,
    },
    tags=["read", "assets"],
)
async def get_asset_income_summary(
    *,
    session: AsyncSession,
    ctx: CallContext,
    start_date: str | None = None,
    asset_group_ids: list[str] | None = None,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    summary = await asset_income_summary_service.get_summary(
        session,
        ws_id,
        ctx.user_id,
        start_date=parse_date(start_date),
        asset_group_ids=parse_uuid_list(asset_group_ids),
    )

    def figures(part) -> dict[str, Any]:
        return {
            "gross": num(part.gross),
            "tax_withheld": num(part.tax_withheld),
            "net": num(part.net),
        }

    return {
        "currency": summary.currency,
        **figures(summary),
        "months": [
            {
                "month": m.month.strftime("%Y-%m"),
                **figures(m),
                "net_by_type": {kind: num(value) for kind, value in m.by_type.items()},
            }
            for m in summary.months
            if m.gross
        ],
        "by_type": [{"income_type": t.income_type, **figures(t)} for t in summary.by_type],
        "by_holding": [
            {
                "asset_id": str(h.asset_id),
                "asset_name": h.asset_name,
                "ticker": h.ticker,
                "is_sold": h.is_sold,
                **figures(h),
            }
            for h in summary.by_holding
        ],
        "unconverted_currencies": summary.unconverted_currencies,
    }
