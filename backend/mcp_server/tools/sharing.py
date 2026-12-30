"""Shared expenses for external clients: dividing an existing expense among a
group's members, and recording or removing payments between them.

Reading groups, balances and settlements is in `groups.py`; a new expense is
shared as it is created, through `propose_create_transaction`.
"""

from __future__ import annotations

import uuid
from datetime import date as date_type
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import HTTPException
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.core.currency import parse_supported_currency
from app.models.account import Account
from app.models.group import GroupMember
from app.models.group_settlement import GroupSettlement
from app.models.transaction import Transaction
from app.schemas.group_settlement import GroupSettlementCreate
from app.schemas.transaction import TransactionUpdate
from app.schemas.transaction_split import TransactionSplitInput, TransactionSplitsInput
from app.services import (
    balance_service,
    group_service,
    reimbursement_service,
    settlement_service,
    split_service,
    transaction_service,
)
from app.services.bookkeeping_sources import BOOKKEEPING_SOURCES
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
from mcp_server.tools.proposals import _APPLY_FIELD, _PROPOSAL_PREFACE, _can_apply

# A bank may post a payment some days off the date people remember.
_MATCH_DAYS = 10
# The same payment recorded twice carries about the same date.
_REPEAT_DAYS = 3
_SETTLEMENT_NOTES_MAX = 1000


async def _members(session: AsyncSession, group_id: uuid.UUID) -> dict[uuid.UUID, Any]:
    """The group's members by id, as columns: on loaded rows `is_self` has been
    projected onto the caller, and settlements go by the stored flag."""
    rows = await session.execute(
        select(
            GroupMember.id, GroupMember.name, GroupMember.linked_user_id, GroupMember.is_self
        ).where(GroupMember.group_id == group_id)
    )
    return {row.id: row for row in rows}


def _tx(tx: Transaction, account: Account | None = None) -> dict[str, Any]:
    item = {
        "id": str(tx.id),
        "description": tx.description,
        "date": tx.date.isoformat(),
        "amount": num(tx.amount),
        "currency": tx.currency,
        "type": tx.type,
    }
    if account is not None:
        item["account_name"] = account.shown_name
    return item


def _message(exc: Exception) -> str:
    return str(exc.detail) if isinstance(exc, HTTPException) else str(exc)


# --- Dividing an existing transaction ----------------------------------------


def _splits_payload(splits: dict[str, Any]) -> TransactionSplitsInput:
    share_type = splits.get("share_type")
    if share_type not in ("equal", "exact", "percent"):
        raise ToolInputError("splits.share_type must be equal, exact or percent")
    rows = []
    for member in splits.get("members") or []:
        member_id = parse_uuid(member.get("member_id"))
        if member_id is None:
            raise ToolInputError("each member needs a member_id")
        amount = pct = None
        if share_type == "exact":
            amount = parse_money(member.get("share_amount"), field="share_amount")
        elif share_type == "percent":
            try:
                pct = Decimal(str(member.get("share_pct")))
            except InvalidOperation as exc:
                raise ToolInputError("share_pct must be a number") from exc
            if not pct.is_finite() or pct <= 0:
                raise ToolInputError("share_pct must be greater than zero")
        rows.append(
            TransactionSplitInput(group_member_id=member_id, share_amount=amount, share_pct=pct)
        )
    if not rows:
        raise ToolInputError("splits.members must not be empty")
    if len({row.group_member_id for row in rows}) != len(rows):
        raise ToolInputError("each member can appear only once")
    return TransactionSplitsInput(share_type=share_type, splits=rows)


@tool(
    name="propose_split_transaction",
    description=_PROPOSAL_PREFACE
    + (
        "Divide an EXISTING transaction among the members of an expense-sharing group, or "
        "stop sharing it with `remove=true`. For an expense that is not in Securo yet, use "
        "propose_create_transaction with group_id and splits instead. Get member ids from "
        "list_groups and include the user's own member (`is_self`) when they pay a part. The "
        "other members then owe their shares to whoever recorded the transaction. It "
        "replaces a division the transaction already has, shown in `replaces`. A transfer, "
        "an expense divided across categories, or one linked to a refund cannot be shared."
    ),
    parameters={
        "type": "object",
        "properties": {
            "transaction_id": {"type": "string", "format": "uuid"},
            "group_id": {"type": "string", "format": "uuid"},
            "splits": {
                "type": "object",
                "properties": {
                    "share_type": {"type": "string", "enum": ["equal", "exact", "percent"]},
                    "members": {
                        "type": "array",
                        "minItems": 1,
                        "items": {
                            "type": "object",
                            "properties": {
                                "member_id": {"type": "string", "format": "uuid"},
                                "share_amount": {
                                    "type": "number",
                                    "description": "For exact: they must add up to the transaction's amount",
                                },
                                "share_pct": {
                                    "type": "number",
                                    "description": "For percent: they must add up to 100",
                                },
                            },
                            "required": ["member_id"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["share_type", "members"],
                "additionalProperties": False,
            },
            "remove": {
                "type": "boolean",
                "default": False,
                "description": "Stop sharing the transaction. Leave out group_id and splits",
            },
            "apply": _APPLY_FIELD,
        },
        "required": ["transaction_id"],
        "additionalProperties": False,
    },
    is_proposal=True,
    external_only=True,
    tags=["propose", "groups"],
)
async def propose_split_transaction(
    *,
    session: AsyncSession,
    ctx: CallContext,
    transaction_id: str,
    group_id: str | None = None,
    splits: dict[str, Any] | None = None,
    remove: bool = False,
    apply: bool = False,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    removing = parse_bool(remove, field="remove", default=False)
    if removing and (group_id or splits):
        return {"error": "pass either remove or a new division, not both"}
    if not removing and not (group_id and splits):
        return {"error": "group_id and splits are both required"}
    tx_id = parse_uuid(transaction_id)
    tx = await transaction_service.get_transaction(session, tx_id, ws_id) if tx_id else None
    if tx is None:
        return {"error": "transaction not found in this workspace"}

    old_ids = [s.group_member_id for s in tx.splits]
    names = {
        row.id: row.name
        for row in await session.execute(
            select(GroupMember.id, GroupMember.name).where(GroupMember.id.in_(old_ids))
        )
    }
    preview: dict[str, Any] = {
        "kind": "split_transaction",
        "transaction": _tx(tx),
        "replaces": [
            {"member_name": names.get(s.group_member_id), "share_amount": num(s.share_amount)}
            for s in tx.splits
        ],
        "apply_endpoint": f"PATCH /api/transactions/{tx.id}",
    }
    if removing:
        if not tx.splits:
            return {"error": "this transaction is not shared"}
        payload = TransactionSplitsInput(share_type="equal", splits=[])
        preview["group_name"], preview["shares"] = None, []
    else:
        assert splits is not None
        payload = _splits_payload(splits)
        if tx.transfer_pair_id is not None:
            return {"error": "a transfer cannot be shared"}
        if tx.source in BOOKKEEPING_SOURCES:
            return {"error": "this transaction cannot be shared"}
        if tx.has_category_lines:
            return {"error": "undo the division across categories before sharing this expense"}
        gid = parse_uuid(group_id)
        group = (
            await group_service.get_group_visible(session, gid, ws_id, ctx.user_id) if gid else None
        )
        if group is None:
            return {"error": "group not found"}
        members = await _members(session, group.id)
        if any(row.group_member_id not in members for row in payload.splits):
            return {"error": "one or more members do not belong to this group"}
        try:
            # The checks and the math the save runs.
            await reimbursement_service.check_edit(session, tx, adds_splits=True)
            await split_service._validate_members(
                session, [row.group_member_id for row in payload.splits], ctx.user_id, ws_id
            )
            shares = split_service._materialize(tx.amount, payload)
        except ValueError as exc:
            return {"error": str(exc)}
        preview["group_id"], preview["group_name"] = str(group.id), group.name
        preview["share_type"] = payload.share_type
        preview["shares"] = [
            {
                "member_id": str(member_id),
                "member_name": members[member_id].name,
                "share_amount": num(amount),
                "share_pct": num(pct),
            }
            for member_id, amount, pct in shares
        ]

    if not _can_apply(ctx, apply):
        return preview
    try:
        saved = await transaction_service.update_transaction(
            session, tx.id, ws_id, ctx.user_id, TransactionUpdate(splits=payload)
        )
    except (ValueError, HTTPException) as exc:
        await session.rollback()
        return {**preview, "error": _message(exc)}
    if saved is None:
        return {**preview, "error": "transaction not found in this workspace"}
    return {**preview, "applied": True}


# --- Payments between members ------------------------------------------------


async def _bank_matches(
    session: AsyncSession,
    ws_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    tx_type: str,
    amount: Decimal,
    currency: str,
    day: date_type,
) -> list[dict[str, Any]]:
    """The user's own entries this payment may already be, not yet tied to one."""
    taken = select(GroupSettlement.id).where(
        or_(
            GroupSettlement.transaction_id == Transaction.id,
            GroupSettlement.receiver_transaction_id == Transaction.id,
        )
    )
    rows = await session.execute(
        select(Transaction, Account)
        .join(Account, Account.id == Transaction.account_id)
        .where(
            Transaction.workspace_id == ws_id,
            Transaction.user_id == user_id,
            Transaction.type == tx_type,
            Transaction.amount == amount,
            Transaction.currency == currency,
            Transaction.date >= day - timedelta(days=_MATCH_DAYS),
            Transaction.date <= day + timedelta(days=_MATCH_DAYS),
            Transaction.source.not_in(BOOKKEEPING_SOURCES),
            Transaction.is_ignored.is_(False),
            Transaction.transfer_pair_id.is_(None),
            ~taken.exists(),
        )
        .order_by(Transaction.date.desc())
        .limit(10)
    )
    return [_tx(tx, account) for tx, account in rows]


async def _own_transaction(
    session: AsyncSession, transaction_id: uuid.UUID, ws_id: uuid.UUID
) -> Transaction:
    tx = await transaction_service.get_transaction(session, transaction_id, ws_id)
    if tx is None:
        raise ValueError("Linked transaction not found")
    return tx


@tool(
    name="propose_record_settlement",
    description=_PROPOSAL_PREFACE
    + (
        "Record that one member of an expense-sharing group paid another back ('Ana paid me "
        "50', 'I settled up with Bob'). This only records a payment made outside Securo: no "
        "money moves. Get member ids from list_groups and the debt from get_group_balances. "
        "`from_member_id` paid, `to_member_id` received.\n\n"
        "The user's own side can also appear in an account. When the user RECEIVED it, "
        "Securo adds a credit to one of their accounts unless `receiver_transaction_id` "
        "names the credit that arrived. When the user PAID it, nothing is added unless you "
        "pass `account_id` (adds the payment there) or `transaction_id` (the payment the "
        "bank shows). `new_entries` lists what would be added. `matching_transactions` lists "
        "entries that look like this same payment: ask the user, and link the right one "
        "instead of adding a second. `possible_duplicates` lists equal payments already "
        "recorded in the group. Only with the user's word that it is a different payment, "
        "pass `allow_duplicate=true`. `balance` is from the user's side: positive means the "
        "other member owes the user."
    ),
    parameters={
        "type": "object",
        "properties": {
            "group_id": {"type": "string", "format": "uuid"},
            "from_member_id": {"type": "string", "format": "uuid", "description": "Who paid"},
            "to_member_id": {"type": "string", "format": "uuid", "description": "Who received"},
            "amount": {"type": "number", "exclusiveMinimum": 0},
            "currency": {"type": "string", "description": "Defaults to the group's currency"},
            "date": {"type": "string", "format": "date", "description": "Defaults to today"},
            "notes": {"type": "string", "maxLength": _SETTLEMENT_NOTES_MAX},
            "account_id": {
                "type": "string",
                "format": "uuid",
                "description": "Only when the user paid: add the payment to this account",
            },
            "transaction_id": {
                "type": "string",
                "format": "uuid",
                "description": "Only when the user paid: the payment already in their account",
            },
            "receiver_account_id": {
                "type": "string",
                "format": "uuid",
                "description": "Only when the user received: add the credit to this account",
            },
            "receiver_transaction_id": {
                "type": "string",
                "format": "uuid",
                "description": "Only when the user received: the credit already in their account",
            },
            "allow_duplicate": {"type": "boolean", "default": False},
            "apply": _APPLY_FIELD,
        },
        "required": ["group_id", "from_member_id", "to_member_id", "amount"],
        "additionalProperties": False,
    },
    is_proposal=True,
    external_only=True,
    tags=["propose", "groups"],
)
async def propose_record_settlement(
    *,
    session: AsyncSession,
    ctx: CallContext,
    group_id: str,
    from_member_id: str,
    to_member_id: str,
    amount: float,
    currency: str | None = None,
    date: str | None = None,
    notes: str | None = None,
    account_id: str | None = None,
    transaction_id: str | None = None,
    receiver_account_id: str | None = None,
    receiver_transaction_id: str | None = None,
    allow_duplicate: bool = False,
    apply: bool = False,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    value = parse_money(amount, field="amount")
    day = parse_date(date) or app_today()
    if notes and len(notes) > _SETTLEMENT_NOTES_MAX:
        raise ToolInputError(f"notes must be at most {_SETTLEMENT_NOTES_MAX} characters")
    gid, payer_id, receiver_id = (
        parse_uuid(group_id), parse_uuid(from_member_id), parse_uuid(to_member_id)
    )
    pay_account, pay_tx = parse_uuid(account_id), parse_uuid(transaction_id)
    get_account, get_tx = parse_uuid(receiver_account_id), parse_uuid(receiver_transaction_id)
    group = await group_service.get_group_visible(session, gid, ws_id, ctx.user_id) if gid else None
    if group is None:
        return {"error": "group not found"}
    members = await _members(session, group.id)
    if (
        payer_id is None
        or receiver_id is None
        or payer_id not in members
        or receiver_id not in members
    ):
        return {"error": "both members must belong to this group"}
    if payer_id == receiver_id:
        return {"error": "the payer and the receiver must be different members"}
    if (pay_account and pay_tx) or (get_account and get_tx):
        return {"error": "pass either an account to add an entry to or an existing one, not both"}
    payer, receiver = members[payer_id], members[receiver_id]
    payer_user, receiver_user = (
        settlement_service._receiver_user_id(group, m.linked_user_id, m.is_self)
        for m in (payer, receiver)
    )
    if (pay_account or pay_tx) and payer_user != ctx.user_id:
        return {"error": "account_id and transaction_id are only for a payment the user made"}
    if (get_account or get_tx) and receiver_user != ctx.user_id:
        return {"error": "receiver_* fields are only for a payment the user received"}

    new_entries: list[dict[str, Any]] = []
    linked: Transaction | None = None
    try:
        code = parse_supported_currency(currency or group.default_currency)
        if not await settlement_service._can_settle_from(session, group, ctx.user_id, payer_id):
            return {"error": "you can only record payments you made in this group"}
        if pay_account:
            account = await session.scalar(
                select(Account).where(
                    Account.id == pay_account,
                    Account.workspace_id == ws_id,
                    Account.is_closed.is_(False),
                )
            )
            if account is None:
                return {"error": "account not found"}
            new_entries.append({"type": "debit", "account_name": account.shown_name})
        if pay_tx:
            linked = await _own_transaction(session, pay_tx, ws_id)
            if linked.type != "debit" or linked.currency != code:
                return {"error": "transaction_id must be a debit in the payment's currency"}
        if get_tx:
            linked = await settlement_service._validate_receiver_transaction(
                session, get_tx, code, value, ws_id, ctx.user_id
            )
        elif receiver_user is not None:
            target = (
                await settlement_service._picked_receiver_account(
                    session, get_account, ws_id, ctx.user_id
                )
                if get_account
                else await settlement_service._pick_default_account_for_user(
                    session, receiver_user, group.workspace_id
                )
            )
            if target is not None:
                own = receiver_user == ctx.user_id
                # Another person's accounts are theirs: say only that it happens.
                new_entries.append(
                    {
                        "type": "credit",
                        "account_name": target.shown_name if own else None,
                        "in_books_of": "the user" if own else receiver.name,
                    }
                )
    except ValueError as exc:
        return {"error": str(exc)}

    # Entries of the user's own account that may be this same payment. They stop
    # the save only when it would add a second one next to them.
    matches: list[dict[str, Any]] = []
    adds_own = False
    if payer_user == ctx.user_id and not pay_tx:
        adds_own = pay_account is not None
        matches = await _bank_matches(
            session, ws_id, ctx.user_id, tx_type="debit", amount=value, currency=code, day=day
        )
    elif receiver_user == ctx.user_id and not get_tx:
        adds_own = bool(new_entries)
        matches = await _bank_matches(
            session, ws_id, ctx.user_id, tx_type="credit", amount=value, currency=code, day=day
        )
    repeats = list(
        await session.scalars(
            select(GroupSettlement).where(
                GroupSettlement.group_id == group.id,
                GroupSettlement.from_member_id == payer_id,
                GroupSettlement.to_member_id == receiver_id,
                GroupSettlement.amount == value,
                GroupSettlement.currency == code,
                GroupSettlement.date >= day - timedelta(days=_REPEAT_DAYS),
                GroupSettlement.date <= day + timedelta(days=_REPEAT_DAYS),
            )
        )
    )

    balance = None
    balances = await balance_service.compute_balances(session, group.id, ws_id, ctx.user_id)
    me = balances["self_member_id"] if balances else None
    if balances and me in (payer_id, receiver_id):
        other = receiver_id if me == payer_id else payer_id
        now = sum(
            (
                line["amount"]
                for line in balances["lines"]
                if line["member_id"] == other and line["currency"] == code
            ),
            Decimal("0"),
        )
        balance = {
            "with": members[other].name,
            "currency": code,
            "before": num(now),
            "after": num(now + value if me == payer_id else now - value),
        }

    preview: dict[str, Any] = {
        "kind": "record_settlement",
        "proposed": {
            "group_id": str(group.id),
            "group_name": group.name,
            "from_member_name": payer.name,
            "to_member_name": receiver.name,
            "amount": num(value),
            "currency": code,
            "date": day.isoformat(),
            "notes": notes or None,
        },
        "balance": balance,
        "linked_transaction": _tx(linked) if linked else None,
        "new_entries": new_entries,
        "matching_transactions": matches,
        "possible_duplicates": [
            {"id": str(s.id), "date": s.date.isoformat(), "amount": num(s.amount)} for s in repeats
        ],
        "apply_endpoint": f"POST /api/groups/{group.id}/settlements",
    }
    if pay_tx and linked and not linked.exclude_from_pnl:
        # The user's share is already spending, and only the debit a settlement
        # adds itself is left out of reports.
        preview["warning"] = (
            "Reports count this bank debit as spending on top of the user's share. To count it "
            "once, offer to set exclude_from_pnl on it with propose_update_transaction"
        )
    if not _can_apply(ctx, apply):
        return preview
    if (repeats or (matches and adds_own)) and not parse_bool(
        allow_duplicate, field="allow_duplicate", default=False
    ):
        return {
            **preview,
            "error": (
                "not saved: this payment may already be in Securo. Ask the user, then link the "
                "matching transaction, or pass allow_duplicate=true if it is a different payment"
            ),
        }
    try:
        saved = await settlement_service.create_settlement(
            session,
            group.id,
            ws_id,
            ctx.user_id,
            GroupSettlementCreate(
                from_member_id=payer_id,
                to_member_id=receiver_id,
                amount=value,
                currency=code,
                date=day,
                notes=notes or None,
                account_id=pay_account,
                transaction_id=pay_tx,
                receiver_account_id=get_account,
                receiver_transaction_id=get_tx,
            ),
        )
    except (ValueError, PermissionError, HTTPException) as exc:
        await session.rollback()
        return {**preview, "error": _message(exc)}
    if saved is None:
        return {**preview, "error": "group not found"}
    return {**preview, "applied": True, "id": str(saved.id)}


@tool(
    name="propose_delete_settlement",
    description=_PROPOSAL_PREFACE
    + (
        "Delete a payment recorded between two members of a group, for one entered by "
        "mistake; the debt it closed is owed again. Get the id from list_group_settlements. "
        "`deleted_transactions` lists the account entries that go with it: only those the "
        "settlement itself added. Transactions from the bank stay. To correct a payment, "
        "delete it and record it again. This cannot be undone."
    ),
    parameters={
        "type": "object",
        "properties": {
            "group_id": {"type": "string", "format": "uuid"},
            "settlement_id": {"type": "string", "format": "uuid"},
            "apply": _APPLY_FIELD,
        },
        "required": ["group_id", "settlement_id"],
        "additionalProperties": False,
    },
    is_proposal=True,
    external_only=True,
    tags=["propose", "groups"],
)
async def propose_delete_settlement(
    *,
    session: AsyncSession,
    ctx: CallContext,
    group_id: str,
    settlement_id: str,
    apply: bool = False,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    gid, sid = parse_uuid(group_id), parse_uuid(settlement_id)
    group = await group_service.get_group_visible(session, gid, ws_id, ctx.user_id) if gid else None
    if group is None:
        return {"error": "group not found"}
    settlement = await session.scalar(
        select(GroupSettlement).where(
            GroupSettlement.id == sid, GroupSettlement.group_id == group.id
        )
    )
    if settlement is None:
        return {"error": "settlement not found in this group"}
    if not await settlement_service._can_settle_from(
        session, group, ctx.user_id, settlement.from_member_id
    ):
        return {"error": "you can only delete payments you made in this group"}

    deleted = []
    for tx_id in {settlement.transaction_id, settlement.receiver_transaction_id}:
        if tx_id is None:
            continue
        tx = await settlement_service._created_by_settlement(session, tx_id, settlement.id, ws_id)
        if tx is not None:
            deleted.append(_tx(tx, await session.get(Account, tx.account_id)))
    members = await _members(session, group.id)
    preview: dict[str, Any] = {
        "kind": "delete_settlement",
        "settlement": {
            "id": str(settlement.id),
            "group_name": group.name,
            "from_member_name": members[settlement.from_member_id].name,
            "to_member_name": members[settlement.to_member_id].name,
            "amount": num(settlement.amount),
            "currency": settlement.currency,
            "date": settlement.date.isoformat(),
            "notes": settlement.notes,
        },
        "deleted_transactions": deleted,
        "apply_endpoint": f"DELETE /api/groups/{group.id}/settlements/{settlement.id}",
    }
    if not _can_apply(ctx, apply):
        return preview
    try:
        done = await settlement_service.delete_settlement(
            session, group.id, settlement.id, ws_id, ctx.user_id
        )
    except (ValueError, PermissionError, HTTPException) as exc:
        await session.rollback()
        return {**preview, "error": _message(exc)}
    if not done:
        return {**preview, "error": "settlement not found in this group"}
    return {**preview, "applied": True}
