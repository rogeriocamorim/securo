"""Everyday entries for external clients: many expenses at once, transfers,
deletions and category upkeep.

Same preview-then-apply contract as `proposals.py`; writes go through the
services the HTTP routes use.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.app_clock import app_today
from app.core.currency import check_transaction_currency
from app.core.money import MAX_MONEY_AMOUNT
from app.models.account import Account
from app.models.category import Category
from app.models.category_group import CategoryGroup
from app.models.transaction import Transaction
from app.schemas.category import CategoryUpdate
from app.schemas.transaction import TransactionCreate, TransferCreate
from app.services import category_service, transaction_service
from mcp_server.auth import CallContext
from mcp_server.registry import ToolInputError, tool
from mcp_server.tools._helpers import (
    like_literal,
    num,
    parse_bool,
    parse_date,
    parse_money,
    parse_uuid,
    parse_uuid_list,
    resolve_workspace_id,
)
from mcp_server.tools.proposals import (
    _APPLY_FIELD,
    _PROPOSAL_PREFACE,
    NOTES_MAX_LENGTH,
    _can_apply,
)

_MAX_BATCH = 50
_MAX_DELETE = 100


async def _accounts(session: AsyncSession, ws_id: uuid.UUID) -> dict[uuid.UUID, Account]:
    rows = await session.scalars(select(Account).where(Account.workspace_id == ws_id))
    return {account.id: account for account in rows}


# --- Many transactions at once ------------------------------------------------


@tool(
    name="propose_create_transactions",
    description=_PROPOSAL_PREFACE
    + (
        "Add several one-off transactions in one go, e.g. a list of expenses the user "
        "dictated or pasted. Up to 50 separate purchases. Not for one receipt with many "
        "items: that is a single expense, use propose_save_receipt. Every row is checked "
        "first and one bad row refuses the whole batch, with `errors` naming it. "
        "`possible_duplicate_of` marks a row that matches an entry with the same account, "
        "day, type and amount; saving those needs allow_duplicates=true, after the user "
        "says they are separate. When applied, rows are saved one by one: read `results`, "
        "and send again only the rows that failed."
    ),
    parameters={
        "type": "object",
        "properties": {
            "transactions": {
                "type": "array",
                "minItems": 1,
                "maxItems": _MAX_BATCH,
                "items": {
                    "type": "object",
                    "properties": {
                        "description": {"type": "string", "minLength": 1, "maxLength": 500},
                        "amount": {
                            "type": "number",
                            "exclusiveMinimum": 0,
                            "maximum": float(MAX_MONEY_AMOUNT),
                        },
                        "type": {
                            "type": "string",
                            "enum": ["debit", "credit"],
                            "description": "debit = expense, credit = income",
                        },
                        "account_id": {"type": "string", "format": "uuid"},
                        "category_id": {"type": "string", "format": "uuid"},
                        "date": {
                            "type": "string",
                            "format": "date",
                            "description": "Defaults to today",
                        },
                        "currency": {
                            "type": "string",
                            "description": "Defaults to the account's currency",
                        },
                        "notes": {"type": "string", "maxLength": NOTES_MAX_LENGTH},
                    },
                    "required": ["description", "amount", "type", "account_id"],
                    "additionalProperties": False,
                },
            },
            "allow_duplicates": {"type": "boolean", "default": False},
            "apply": _APPLY_FIELD,
        },
        "required": ["transactions"],
        "additionalProperties": False,
    },
    is_proposal=True,
    external_only=True,
    tags=["propose", "transactions"],
)
async def propose_create_transactions(
    *,
    session: AsyncSession,
    ctx: CallContext,
    transactions: list[dict[str, Any]],
    allow_duplicates: bool = False,
    apply: bool = False,
) -> dict[str, Any]:
    if not transactions or len(transactions) > _MAX_BATCH:
        raise ToolInputError(f"transactions must hold between 1 and {_MAX_BATCH} rows")
    ws_id = await resolve_workspace_id(session, ctx)
    accounts = await _accounts(session, ws_id)
    categories = {
        category.id: category.name
        for category in await session.scalars(
            select(Category).where(Category.workspace_id == ws_id)
        )
    }

    rows: list[dict[str, Any]] = []
    payloads: list[TransactionCreate] = []
    errors: list[dict[str, Any]] = []
    for index, raw in enumerate(transactions):
        try:
            payload = _transaction_payload(raw, accounts, categories)
        except ValueError as exc:
            errors.append({"index": index, "error": str(exc)})
            continue
        payloads.append(payload)
        rows.append(
            {
                "index": index,
                "description": payload.description,
                "amount": num(payload.amount),
                "currency": payload.currency,
                "type": payload.type,
                "date": payload.date.isoformat(),
                "account_id": str(payload.account_id),
                "account_name": accounts[payload.account_id].shown_name,
                "category_id": str(payload.category_id) if payload.category_id else None,
                "category_name": categories.get(payload.category_id) if payload.category_id else None,
                "possible_duplicate_of": await _same_entry(session, ws_id, payload),
            }
        )
    totals: dict[tuple[str, str], Decimal] = {}
    for payload in payloads:
        key = (payload.currency or "", payload.type)
        totals[key] = totals.get(key, Decimal("0")) + payload.amount
    preview: dict[str, Any] = {
        "kind": "create_transactions",
        "proposed": rows,
        "count": len(rows),
        "totals": [
            {"currency": currency, "type": tx_type, "amount": num(amount)}
            for (currency, tx_type), amount in totals.items()
        ],
    }
    if errors:
        return {**preview, "errors": errors, "error": "nothing was saved: fix the rows in errors"}
    if not _can_apply(ctx, apply):
        return preview
    if any(row["possible_duplicate_of"] for row in rows) and not parse_bool(
        allow_duplicates, field="allow_duplicates", default=False
    ):
        return {
            **preview,
            "error": (
                "nothing was saved: some rows may already be in Securo. Ask the user, then "
                "leave those rows out or pass allow_duplicates=true"
            ),
        }

    results: list[dict[str, Any]] = []
    for index, payload in enumerate(payloads):
        try:
            created = await transaction_service.create_transaction(
                session, ws_id, ctx.user_id, payload
            )
            results.append({"index": index, "id": str(created.id)})
        except ValueError as exc:
            await session.rollback()
            results.append({"index": index, "error": str(exc)})
    saved = sum(1 for result in results if "id" in result)
    answer = {**preview, "applied": saved > 0, "created_count": saved, "results": results}
    if saved < len(results):
        answer["error"] = f"{len(results) - saved} of {len(results)} rows were not saved"
    return answer


def _transaction_payload(
    raw: dict[str, Any],
    accounts: dict[uuid.UUID, Account],
    categories: dict[uuid.UUID, str],
) -> TransactionCreate:
    """One validated row; raises ValueError with what is wrong with it."""
    description = str(raw.get("description") or "").strip()
    if not description:
        raise ValueError("description is required")
    if raw.get("type") not in ("debit", "credit"):
        raise ValueError("type must be 'debit' or 'credit'")
    account_id = parse_uuid(raw.get("account_id"))
    account = accounts.get(account_id) if account_id else None
    if account is None:
        raise ValueError("account not found")
    category_id = parse_uuid(raw.get("category_id"))
    if category_id is not None and category_id not in categories:
        raise ValueError("category not found")
    notes = raw.get("notes") or None
    if notes and len(notes) > NOTES_MAX_LENGTH:
        raise ValueError(f"notes must be at most {NOTES_MAX_LENGTH} characters")
    currency = raw.get("currency")
    return TransactionCreate(
        description=description,
        amount=parse_money(raw.get("amount"), field="amount"),
        date=parse_date(raw.get("date")) or app_today(),
        type=raw["type"],
        account_id=account.id,
        category_id=category_id,
        currency=(
            check_transaction_currency(currency.strip().upper(), account.currency)
            if currency
            else account.currency
        ),
        notes=notes,
    )


async def _same_entry(
    session: AsyncSession, ws_id: uuid.UUID, payload: TransactionCreate
) -> dict[str, Any] | None:
    match = (
        await session.execute(
            select(Transaction.id, Transaction.description)
            .where(
                Transaction.workspace_id == ws_id,
                Transaction.account_id == payload.account_id,
                Transaction.type == payload.type,
                Transaction.amount == payload.amount,
                Transaction.date == payload.date,
            )
            .limit(1)
        )
    ).first()
    return {"id": str(match.id), "description": match.description} if match else None


# --- Deleting -----------------------------------------------------------------


@tool(
    name="propose_delete_transactions",
    description=_PROPOSAL_PREFACE
    + (
        "Permanently delete transactions. The preview lists every row that goes, "
        "including `also_deleted`: the other side of a transfer, and further "
        "installments when `installments` asks for them. Show the user all of them "
        "before confirming; there is no undo. A row imported from the bank "
        "(`from_bank`) is not imported again. To keep a row but leave it out of "
        "reports, use propose_update_transaction with is_ignored instead."
    ),
    parameters={
        "type": "object",
        "properties": {
            "transaction_ids": {
                "type": "array",
                "items": {"type": "string", "format": "uuid"},
                "minItems": 1,
                "maxItems": _MAX_DELETE,
            },
            "installments": {
                "type": "string",
                "enum": ["this", "future", "all"],
                "default": "this",
                "description": (
                    "For one row of an installment series: only it, it and the later "
                    "ones, or the whole series"
                ),
            },
            "apply": _APPLY_FIELD,
        },
        "required": ["transaction_ids"],
        "additionalProperties": False,
    },
    is_proposal=True,
    external_only=True,
    tags=["propose", "transactions"],
)
async def propose_delete_transactions(
    *,
    session: AsyncSession,
    ctx: CallContext,
    transaction_ids: list[str],
    installments: str = "this",
    apply: bool = False,
) -> dict[str, Any]:
    if installments not in ("this", "future", "all"):
        raise ToolInputError("installments must be 'this', 'future' or 'all'")
    ids = list(dict.fromkeys(parse_uuid_list(transaction_ids) or []))
    if not ids or len(ids) > _MAX_DELETE:
        raise ToolInputError(f"transaction_ids must hold between 1 and {_MAX_DELETE} ids")
    if installments != "this" and len(ids) != 1:
        raise ToolInputError("installments applies to one transaction at a time")

    ws_id = await resolve_workspace_id(session, ctx)

    async def load(*conditions) -> list[Transaction]:
        rows = await session.scalars(
            select(Transaction)
            .where(Transaction.workspace_id == ws_id, *conditions)
            .options(selectinload(Transaction.account))
            .order_by(Transaction.date, Transaction.id)
        )
        return list(rows)

    chosen = await load(Transaction.id.in_(ids))
    missing = [str(i) for i in ids if i not in {tx.id for tx in chosen}]
    if missing:
        return {"error": "some transactions were not found, nothing was deleted", "missing_ids": missing}

    related: list[Transaction] = []
    first = chosen[0]
    if installments != "this" and first.installment_series_id is not None:
        related = [
            tx
            for tx in await load(Transaction.installment_series_id == first.installment_series_id)
            if tx.id != first.id
            and (
                installments == "all"
                or (tx.installment_number or 0) > (first.installment_number or 0)
            )
        ]
    pairs = {tx.transfer_pair_id for tx in [*chosen, *related] if tx.transfer_pair_id}
    if pairs:
        listed = [tx.id for tx in [*chosen, *related]]
        related += await load(
            Transaction.transfer_pair_id.in_(pairs), Transaction.id.notin_(listed)
        )

    preview = {
        "kind": "delete_transactions",
        "affected": [_deleted_row(tx) for tx in chosen],
        "also_deleted": [_deleted_row(tx) for tx in related],
        "affected_count": len(chosen) + len(related),
    }
    if not _can_apply(ctx, apply):
        return preview
    try:
        if installments == "this":
            await transaction_service.bulk_delete_transactions(session, ws_id, ids)
        elif not await transaction_service.delete_transaction(
            session, ids[0], ws_id, installments
        ):
            return {**preview, "error": "transaction not found"}
    except ValueError as exc:
        await session.rollback()
        return {**preview, "error": str(exc)}
    return {**preview, "applied": True, "deleted_count": preview["affected_count"]}


def _deleted_row(tx: Transaction) -> dict[str, Any]:
    return {
        "id": str(tx.id),
        "description": tx.description,
        "date": tx.date.isoformat(),
        "amount": num(tx.amount),
        "currency": tx.currency,
        "type": tx.type,
        "account_name": tx.account.shown_name if tx.account else None,
        "from_bank": tx.source == "sync",
    }


# --- Transfers ----------------------------------------------------------------


@tool(
    name="propose_create_transfer",
    description=_PROPOSAL_PREFACE
    + (
        "Record money moved between two of the user's own accounts, e.g. 'I moved 500 "
        "to savings' or paying a card from checking. It writes both sides, linked, and "
        "neither counts as income or expense. It only records: no money moves at the "
        "bank. If both sides are already in Securo, use propose_link_transfer instead."
    ),
    parameters={
        "type": "object",
        "properties": {
            "from_account_id": {"type": "string", "format": "uuid"},
            "to_account_id": {"type": "string", "format": "uuid"},
            "amount": {
                "type": "number",
                "exclusiveMinimum": 0,
                "maximum": float(MAX_MONEY_AMOUNT),
                "description": "What left the source account, in its currency",
            },
            "destination_amount": {
                "type": "number",
                "exclusiveMinimum": 0,
                "maximum": float(MAX_MONEY_AMOUNT),
                "description": (
                    "Only between accounts in different currencies: what arrived, in the "
                    "destination's currency. Left out, it is converted at the day's rate"
                ),
            },
            "date": {"type": "string", "format": "date", "description": "Defaults to today"},
            "description": {"type": "string", "minLength": 1, "maxLength": 500},
            "notes": {"type": "string", "maxLength": NOTES_MAX_LENGTH},
            "apply": _APPLY_FIELD,
        },
        "required": ["from_account_id", "to_account_id", "amount", "description"],
        "additionalProperties": False,
    },
    is_proposal=True,
    external_only=True,
    tags=["propose", "transactions"],
)
async def propose_create_transfer(
    *,
    session: AsyncSession,
    ctx: CallContext,
    from_account_id: str,
    to_account_id: str,
    amount: float,
    description: str,
    destination_amount: float | None = None,
    date: str | None = None,
    notes: str | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    description = description.strip()
    if not description:
        raise ToolInputError("description is required")
    if notes and len(notes) > NOTES_MAX_LENGTH:
        raise ToolInputError(f"notes must be at most {NOTES_MAX_LENGTH} characters")
    sent = parse_money(amount, field="amount")
    received = (
        parse_money(destination_amount, field="destination_amount")
        if destination_amount is not None
        else None
    )
    ws_id = await resolve_workspace_id(session, ctx)
    accounts = await _accounts(session, ws_id)
    source = accounts.get(parse_uuid(from_account_id))  # type: ignore[arg-type]
    target = accounts.get(parse_uuid(to_account_id))  # type: ignore[arg-type]
    if source is None or target is None:
        return {"error": f"{'source' if source is None else 'destination'} account not found"}
    if source.id == target.id:
        return {"error": "cannot transfer to the same account"}
    same_currency = source.currency == target.currency
    if same_currency and received is not None:
        return {"error": "destination_amount is only for accounts in different currencies"}

    day = parse_date(date) or app_today()
    preview = {
        "kind": "create_transfer",
        "proposed": {
            "description": description,
            "date": day.isoformat(),
            "from_account": {"id": str(source.id), "name": source.shown_name},
            "to_account": {"id": str(target.id), "name": target.shown_name},
            "amount": num(sent),
            "currency": source.currency,
            "destination_amount": num(sent if same_currency else received),
            "destination_currency": target.currency,
            "converted_on_save": not same_currency and received is None,
            "notes": notes or None,
        },
    }
    if not _can_apply(ctx, apply):
        return preview
    try:
        debit, credit = await transaction_service.create_transfer(
            session,
            ws_id,
            ctx.user_id,
            TransferCreate(
                from_account_id=source.id,
                to_account_id=target.id,
                amount=sent,
                destination_amount=received,
                date=day,
                description=description,
                notes=notes or None,
            ),
        )
    except ValueError as exc:
        await session.rollback()
        return {**preview, "error": str(exc)}
    return {
        **preview,
        "applied": True,
        "transfer_pair_id": str(debit.transfer_pair_id),
        "transaction_ids": [str(debit.id), str(credit.id)],
        "received_amount": num(credit.amount),
    }


# --- Categories ---------------------------------------------------------------


@tool(
    name="propose_update_category",
    description=_PROPOSAL_PREFACE
    + (
        "Rename a category, move it to another group, or change its icon, color or "
        "whether it is income. Its transactions keep it. Pass only what changes. "
        "Changing `is_income` also changes how past credits in it count in reports."
    ),
    parameters={
        "type": "object",
        "properties": {
            "category_id": {"type": "string", "format": "uuid"},
            "name": {"type": "string", "minLength": 1, "maxLength": 100},
            "group_id": {"type": "string", "format": "uuid"},
            "remove_from_group": {"type": "boolean", "default": False},
            "icon": {"type": "string", "maxLength": 50},
            "color": {"type": "string", "pattern": "^#[0-9a-fA-F]{6}$"},
            "is_income": {"type": "boolean"},
            "apply": _APPLY_FIELD,
        },
        "required": ["category_id"],
        "additionalProperties": False,
    },
    is_proposal=True,
    external_only=True,
    tags=["propose", "categories"],
)
async def propose_update_category(
    *,
    session: AsyncSession,
    ctx: CallContext,
    category_id: str,
    name: str | None = None,
    group_id: str | None = None,
    remove_from_group: bool = False,
    icon: str | None = None,
    color: str | None = None,
    is_income: bool | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    category = await _category(session, ws_id, category_id)
    if category is None:
        return {"error": "category not found"}
    remove_from_group = parse_bool(remove_from_group, field="remove_from_group", default=False)
    if group_id and remove_from_group:
        return {"error": "pass either group_id or remove_from_group, not both"}

    wanted: dict[str, Any] = {
        key: value
        for key, value in {"name": name, "icon": icon, "color": color}.items()
        if value is not None
    }
    if is_income is not None:
        wanted["is_income"] = parse_bool(is_income, field="is_income")
    if remove_from_group:
        wanted["group_id"] = None
    elif group_id:
        wanted["group_id"] = parse_uuid(group_id)
        known = await session.scalar(
            select(CategoryGroup.id).where(
                CategoryGroup.id == wanted["group_id"], CategoryGroup.workspace_id == ws_id
            )
        )
        if known is None:
            return {"error": "category group not found"}
    try:
        data = CategoryUpdate(**wanted)
    except ValueError as exc:
        raise ToolInputError(str(exc)) from exc
    changes = {
        key: value
        for key, value in data.model_dump(exclude_unset=True).items()
        if value != getattr(category, key)
    }
    if not changes:
        return {"error": "nothing to change"}
    if "name" in changes:
        taken = await session.scalar(
            select(Category.name)
            .where(
                Category.workspace_id == ws_id,
                Category.id != category.id,
                func.lower(Category.name).like(
                    like_literal(changes["name"].lower()), escape="\\"
                ),
            )
            .limit(1)
        )
        if taken:
            return {"error": f"a category named {taken!r} already exists"}

    preview = {
        "kind": "update_category",
        "target": _category_summary(category),
        "changes": {k: str(v) if isinstance(v, uuid.UUID) else v for k, v in changes.items()},
    }
    if not _can_apply(ctx, apply):
        return preview
    try:
        updated = await category_service.update_category(
            session, category.id, ws_id, CategoryUpdate(**changes)
        )
    except ValueError as exc:
        await session.rollback()
        return {**preview, "error": str(exc)}
    if updated is None:
        return {**preview, "error": "category not found"}
    return {**preview, "applied": True, "id": str(updated.id)}


@tool(
    name="propose_delete_category",
    description=_PROPOSAL_PREFACE
    + (
        "Delete a category. `in_use` shows what is filed under it. When anything is, "
        "`move_to_category_id` is required: its transactions, budgets, recurring "
        "entries and rules move there first, so no transaction is lost. Ask the user "
        "where they should go. Also the way to merge two categories."
    ),
    parameters={
        "type": "object",
        "properties": {
            "category_id": {"type": "string", "format": "uuid"},
            "move_to_category_id": {"type": "string", "format": "uuid"},
            "apply": _APPLY_FIELD,
        },
        "required": ["category_id"],
        "additionalProperties": False,
    },
    is_proposal=True,
    external_only=True,
    tags=["propose", "categories"],
)
async def propose_delete_category(
    *,
    session: AsyncSession,
    ctx: CallContext,
    category_id: str,
    move_to_category_id: str | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    category = await _category(session, ws_id, category_id)
    if category is None:
        return {"error": "category not found"}
    destination = None
    if move_to_category_id:
        destination = await _category(session, ws_id, move_to_category_id)
        if destination is None:
            return {"error": "destination category not found"}
        if destination.id == category.id:
            return {"error": "a category cannot be moved into itself"}

    usage = await category_service.get_category_usage(session, ws_id, category.id)
    preview = {
        "kind": "delete_category",
        "target": _category_summary(category),
        "in_use": {
            "transactions": usage.transactions,
            "budgets": usage.budgets,
            "recurring_transactions": usage.recurring_transactions,
            "rules": [rule.name for rule in usage.rules],
        },
        "move_to": _category_summary(destination) if destination else None,
    }
    if destination is None and not usage.is_empty:
        return {**preview, "error": "category is in use: move_to_category_id is required"}
    if not _can_apply(ctx, apply):
        return preview
    try:
        deleted = await category_service.delete_category(
            session,
            category.id,
            ws_id,
            transfer_to_id=destination.id if destination else None,
        )
    except ValueError as exc:
        await session.rollback()
        return {**preview, "error": str(exc)}
    if not deleted:
        return {**preview, "error": "category not found"}
    return {**preview, "applied": True, "deleted": True}


async def _category(session: AsyncSession, ws_id: uuid.UUID, raw_id: str) -> Category | None:
    category_id = parse_uuid(raw_id)
    return await category_service.get_category(session, category_id, ws_id) if category_id else None


def _category_summary(category: Category) -> dict[str, Any]:
    return {
        "id": str(category.id),
        "name": category.name,
        "group_id": str(category.group_id) if category.group_id else None,
        "icon": category.icon,
        "color": category.color,
        "is_income": bool(category.is_income),
    }
