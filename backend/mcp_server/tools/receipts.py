"""Save a receipt the caller has already read.

The client's model reads the photo; this tool gets its items as text, so no
AI provider of the instance is involved. One receipt is one transaction, with
the amount the bank reports, divided across categories by the same lines the
app uses (ADR 0017).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date as date_type
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.currency import check_transaction_currency
from app.core.money import MAX_MONEY_AMOUNT
from app.models.account import Account
from app.models.category import Category
from app.models.transaction import Transaction
from app.models.workspace import Workspace
from app.schemas.category import CategoryCreate
from app.schemas.transaction import TransactionCreate, TransactionUpdate
from app.schemas.transaction_category_line import (
    TransactionCategoryLineInput,
    TransactionCategoryLinesInput,
)
from app.services import (
    category_line_service,
    category_service,
    payee_service,
    transaction_service,
)
from app.services.document_extraction_service import receipt_window
from app.services.module_service import ModuleId, resolve_modules
from mcp_server.auth import CallContext
from mcp_server.registry import ToolInputError, tool
from mcp_server.tools._helpers import (
    num,
    parse_bool,
    parse_date,
    parse_money,
    parse_uuid,
    resolve_workspace_id,
)
from mcp_server.tools.proposals import (
    _APPLY_FIELD,
    _PROPOSAL_PREFACE,
    NOTES_MAX_LENGTH,
    _can_apply,
)

_MAX_ITEMS = 200
_LINE_NOTES_MAX_LENGTH = 500


@dataclass
class _Part:
    """What one category takes of the receipt."""

    name: str
    category_id: uuid.UUID | None = None
    create: CategoryCreate | None = None
    subtotal: Decimal = Decimal("0")
    amount: Decimal = Decimal("0")
    items: list[str] = field(default_factory=list)


def _item_notes(items: list[str], limit: int) -> str | None:
    # A '#' in the notes of a transaction makes a tag; an item code is not one.
    text = ", ".join(item.replace("#", "") for item in items if item)
    if len(text) > limit:
        text = text[: limit - 1].rstrip(" ,") + "…"
    return text or None


async def _group_by_category(
    session: AsyncSession, ws_id: uuid.UUID, items: list[dict[str, Any]]
) -> list[_Part]:
    """The receipt's items summed per category, in the order they first appear."""
    categories = (
        await session.scalars(select(Category).where(Category.workspace_id == ws_id))
    ).all()
    by_id = {category.id: category for category in categories}
    by_name: dict[str, Category] = {}
    for category in categories:
        by_name.setdefault(category.name.strip().casefold(), category)
    usable = await category_service.get_assignable_category_ids(session, ws_id)

    parts: dict[Any, _Part] = {}
    for position, item in enumerate(items, start=1):
        where = f"items[{position}]"
        amount = parse_money(item.get("amount"), field=f"{where}.amount")
        new = item.get("new_category")
        category_id = item.get("category_id")
        if bool(new) == bool(category_id):
            raise ToolInputError(f"{where} needs either category_id or new_category")

        create: CategoryCreate | None = None
        if new:
            try:
                create = CategoryCreate(**{k: v for k, v in new.items() if v is not None})
            except (ValueError, TypeError) as exc:
                raise ToolInputError(f"{where}.new_category is not valid: {exc}") from exc
            category = by_name.get(create.name.casefold())
        else:
            try:
                category = by_id.get(uuid.UUID(str(category_id)))
            except ValueError as exc:
                raise ToolInputError(f"{where}.category_id must be a uuid") from exc
            if category is None:
                raise ToolInputError(f"{where}: category not found")

        if category is not None:
            if category.id not in usable or category.is_ignored:
                raise ToolInputError(
                    f"{where}: the category {category.name!r} is hidden or ignored, choose another"
                )
            part = parts.setdefault(
                category.id, _Part(name=category.name, category_id=category.id)
            )
        else:
            assert create is not None
            part = parts.setdefault(create.name.casefold(), _Part(name=create.name, create=create))
        part.subtotal += amount
        part.items.append(str(item.get("description") or "").strip())
    return list(parts.values())


def _settle_amounts(parts: list[_Part], total: Decimal, adjustments: Decimal) -> None:
    """Give each part its share of the total, refusing a receipt that does not add up."""
    items_total = sum((part.subtotal for part in parts), Decimal("0"))
    difference = total - (items_total + adjustments)
    if difference:
        raise ToolInputError(
            f"the receipt does not add up: items {items_total} + adjustments {adjustments} "
            f"= {items_total + adjustments}, but total is {total} (difference {difference}). "
            "Read it again or ask the user; do not invent an item to close the gap"
        )
    if not adjustments:
        amounts = [part.subtotal for part in parts]
    else:
        # Tax, tips and discounts follow each category's weight, to the cent.
        try:
            amounts = category_line_service._distribute(total, [p.subtotal for p in parts])
        except ValueError as exc:
            raise ToolInputError(str(exc)) from exc
    for part, amount in zip(parts, amounts, strict=True):
        part.amount = amount


async def _possible_duplicates(
    session: AsyncSession, ws_id: uuid.UUID, total: Decimal, day: date_type
) -> list[dict[str, Any]]:
    first, last = receipt_window(day)
    rows = (
        await session.execute(
            select(Transaction, Account)
            .join(Account, Account.id == Transaction.account_id)
            .where(
                Transaction.workspace_id == ws_id,
                Transaction.type == "debit",
                Transaction.amount == total,
                Transaction.date >= first,
                Transaction.date <= last,
            )
            .limit(50)
        )
    ).all()
    rows = sorted(rows, key=lambda row: abs((row[0].date - day).days))
    return [
        {
            "id": str(tx.id),
            "description": tx.description,
            "date": tx.date.isoformat(),
            "amount": num(tx.amount),
            "currency": tx.currency,
            "account_name": account.shown_name,
            "is_category_split": bool(tx.has_category_lines),
        }
        for tx, account in rows[:5]
    ]


async def _refusal_for_existing(
    session: AsyncSession, tx: Transaction, *, total: Decimal, currency: str | None, parts: int
) -> str | None:
    """Why this receipt cannot be laid over `tx`, so the preview says it first."""
    if tx.type != "debit":
        return "transaction_id must be an expense"
    if tx.amount != total:
        return (
            f"that transaction is {tx.amount} {tx.currency} and the receipt totals {total}; "
            "check that it is the same purchase"
        )
    if currency and currency.strip().upper() != tx.currency:
        return f"that transaction is in {tx.currency}, not {currency.strip().upper()}"
    if parts > 1:
        return await category_line_service.split_block_reason(session, tx)
    if tx.has_category_lines:
        return "that transaction is already split across categories; undo the split in the app first"
    return None


@tool(
    name="propose_save_receipt",
    description=_PROPOSAL_PREFACE
    + (
        "Save a purchase receipt you have read (from a photo, scan or text) as ONE "
        "expense divided across categories. Send every item with its price and "
        "category: an existing `category_id` from list_categories, or `new_category` "
        "when none fits (it is created together with the expense; a name that already "
        "exists is reused). Items of the same category are added up for you. "
        "Item prices are what the line costs in total (quantity x unit price), after any "
        "discount printed on that line; leave out free items. Put tax, tips, fees and "
        "general discounts that are not already in the prices in `adjustments` "
        "(discounts negative): they are spread over the categories. Items plus "
        "adjustments must equal `total` exactly, or the call is refused with the "
        "difference.\n\n"
        "`possible_duplicates` lists expenses of the same amount around that date. The "
        "bank may already have imported this purchase: ask the user, then either pass "
        "that expense's id as `transaction_id` to divide it, or, only if they say it is "
        "a different purchase, `allow_duplicate=true`. For a refund use "
        "propose_create_transaction instead."
    ),
    parameters={
        "type": "object",
        "properties": {
            "merchant": {"type": "string", "minLength": 1, "maxLength": 500},
            "date": {"type": "string", "format": "date", "description": "Date printed on the receipt"},
            "total": {
                "type": "number",
                "exclusiveMinimum": 0,
                "maximum": float(MAX_MONEY_AMOUNT),
                "description": "What was paid",
            },
            "account_id": {
                "type": "string",
                "format": "uuid",
                "description": "Account or card that paid. Required unless transaction_id is set",
            },
            "currency": {"type": "string", "description": "Defaults to the account's currency"},
            "items": {
                "type": "array",
                "minItems": 1,
                "maxItems": _MAX_ITEMS,
                "items": {
                    "type": "object",
                    "properties": {
                        "description": {"type": "string", "minLength": 1, "maxLength": 200},
                        "amount": {"type": "number", "exclusiveMinimum": 0},
                        "category_id": {"type": "string", "format": "uuid"},
                        "new_category": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string", "minLength": 1, "maxLength": 100},
                                "group_id": {"type": "string", "format": "uuid"},
                                "icon": {"type": "string", "maxLength": 50},
                                "color": {"type": "string", "pattern": "^#[0-9a-fA-F]{6}$"},
                            },
                            "required": ["name"],
                            "additionalProperties": False,
                        },
                    },
                    "required": ["description", "amount"],
                    "additionalProperties": False,
                },
            },
            "adjustments": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "label": {"type": "string", "description": "e.g. 'Tax', 'Tip', 'Coupon'"},
                        "amount": {"type": "number", "description": "Negative for a discount"},
                    },
                    "required": ["label", "amount"],
                    "additionalProperties": False,
                },
            },
            "transaction_id": {
                "type": "string",
                "format": "uuid",
                "description": "An expense already in Securo that is this purchase",
            },
            "allow_duplicate": {"type": "boolean", "default": False},
            "apply": _APPLY_FIELD,
        },
        "required": ["merchant", "date", "total", "items"],
        "additionalProperties": False,
    },
    is_proposal=True,
    external_only=True,
    tags=["propose", "transactions"],
)
async def propose_save_receipt(
    *,
    session: AsyncSession,
    ctx: CallContext,
    merchant: str,
    date: str,
    total: float,
    items: list[dict[str, Any]],
    account_id: str | None = None,
    currency: str | None = None,
    adjustments: list[dict[str, Any]] | None = None,
    transaction_id: str | None = None,
    allow_duplicate: bool = False,
    apply: bool = False,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    merchant = merchant.strip()
    if not merchant:
        raise ToolInputError("merchant is required")
    day = parse_date(date)
    if day is None:
        raise ToolInputError("date is required")
    if not items or len(items) > _MAX_ITEMS:
        raise ToolInputError(f"items must hold between 1 and {_MAX_ITEMS} entries")
    paid = parse_money(total, field="total")
    extras = sum(
        (
            parse_money(entry.get("amount"), field="adjustments.amount", signed=True)
            for entry in adjustments or []
        ),
        Decimal("0"),
    )
    parts = await _group_by_category(session, ws_id, items)
    _settle_amounts(parts, paid, extras)

    existing: Transaction | None = None
    if transaction_id:
        existing = await session.scalar(
            select(Transaction)
            .where(Transaction.id == parse_uuid(transaction_id), Transaction.workspace_id == ws_id)
            .options(selectinload(Transaction.account))
        )
        if existing is None:
            return {"error": "transaction not found"}
        refusal = await _refusal_for_existing(
            session, existing, total=paid, currency=currency, parts=len(parts)
        )
        if refusal:
            return {"error": refusal}
        account = existing.account
        resolved_currency = existing.currency
    else:
        if not account_id:
            return {"error": "account_id is required: ask the user which account or card paid"}
        account = await session.scalar(
            select(Account).where(
                Account.id == parse_uuid(account_id), Account.workspace_id == ws_id
            )
        )
        if account is None:
            return {"error": "account not found"}
        try:
            resolved_currency = (
                check_transaction_currency(currency.strip().upper(), account.currency)
                if currency
                else account.currency
            )
        except ValueError as exc:
            return {"error": str(exc)}

    duplicates = [] if existing else await _possible_duplicates(session, ws_id, paid, day)
    account_ref = account.id
    preview: dict[str, Any] = {
        "kind": "save_receipt",
        "mode": "divide_existing" if existing else "create",
        "proposed": {
            "merchant": merchant,
            "date": (existing.date if existing else day).isoformat(),
            "total": num(paid),
            "currency": resolved_currency,
            "account_id": str(account.id),
            "account_name": account.shown_name,
            "adjustments_total": num(extras),
            "categories": [
                {
                    "category_id": str(part.category_id) if part.category_id else None,
                    "category_name": part.name,
                    "is_new": part.category_id is None,
                    "amount": num(part.amount),
                    "items": part.items,
                }
                for part in parts
            ],
        },
        "transaction": (
            {
                "id": str(existing.id),
                "description": existing.description,
                "replaces_split": bool(existing.has_category_lines),
            }
            if existing
            else None
        ),
        "possible_duplicates": duplicates,
    }
    if not _can_apply(ctx, apply):
        return preview
    if duplicates and not parse_bool(allow_duplicate, field="allow_duplicate", default=False):
        return {
            **preview,
            "error": (
                "not saved: this purchase may already be in Securo. Ask the user, then pass "
                "transaction_id to divide that expense or allow_duplicate=true for a new one"
            ),
        }

    existing_id = existing.id if existing else None
    existing_notes = existing.notes if existing else None
    try:
        # One commit for all of it: the new categories wait for the expense.
        for part in parts:
            if part.create is not None:
                created = await category_service.create_category(
                    session, ws_id, ctx.user_id, part.create, commit=False
                )
                part.category_id = created.id
        single = parts[0].category_id if len(parts) == 1 else None
        lines = (
            None
            if single
            else TransactionCategoryLinesInput(
                share_type="exact",
                lines=[
                    TransactionCategoryLineInput(
                        category_id=part.category_id,
                        amount=part.amount,
                        notes=_item_notes(part.items, _LINE_NOTES_MAX_LENGTH),
                    )
                    for part in parts
                    if part.category_id is not None
                ],
            )
        )
        notes = _item_notes(parts[0].items, NOTES_MAX_LENGTH) if single else None
        if existing_id is not None:
            changes: dict[str, Any] = {"category_lines": lines} if lines else {"category_id": single}
            if notes and not existing_notes:
                changes["notes"] = notes
            saved = await transaction_service.update_transaction(
                session, existing_id, ws_id, ctx.user_id, TransactionUpdate(**changes)
            )
            if saved is None:
                raise ValueError("transaction not found")
        else:
            workspace = await session.get(Workspace, ws_id)
            payee_id = None
            if workspace is not None and ModuleId.PAYEES.value in resolve_modules(workspace):
                payee = await payee_service.get_or_create_payee(
                    session, ctx.user_id, merchant, workspace_id=ws_id, source="manual"
                )
                payee_id = payee.id
            saved = await transaction_service.create_transaction(
                session,
                ws_id,
                ctx.user_id,
                TransactionCreate(
                    description=merchant,
                    amount=paid,
                    date=day,
                    type="debit",
                    currency=resolved_currency,
                    account_id=account_ref,
                    payee_id=payee_id,
                    category_id=single,
                    category_lines=lines,
                    notes=notes,
                    # A receipt is the proof the money already moved.
                    is_paid=True,
                ),
            )
    except ValueError as exc:
        await session.rollback()
        return {**preview, "error": str(exc)}
    return {**preview, "applied": True, "id": str(saved.id)}
