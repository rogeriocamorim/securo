"""Credit card bills, and refunds or money paid back linked to an expense."""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.transaction import Transaction
from app.schemas.reimbursement import ReimbursementAllocationInput, TransactionReimbursementsRead
from app.services import account_service, reimbursement_service, transaction_service
from mcp_server.auth import CallContext
from mcp_server.registry import ToolInputError, tool
from mcp_server.tools._helpers import (
    num,
    parse_date,
    parse_money,
    parse_uuid,
    parse_uuid_list,
    resolve_workspace_id,
)
from mcp_server.tools.proposals import _APPLY_FIELD, _PROPOSAL_PREFACE, _can_apply


def _bill(bill: dict[str, Any] | None) -> dict[str, Any] | None:
    """What was paid of one bill, from a `Settlement` or its schema as a dict."""
    if bill is None:
        return None
    paid_on = bill["last_payment_date"]
    return {
        "due_date": bill["due_date"].isoformat(),
        "total": num(bill["total_amount"]),
        "currency": bill["currency"],
        "status": bill["status"],
        "paid": num(bill["paid_amount"]),
        "pending_payment": num(bill["pending_amount"]),
        "remaining": num(bill["remaining_amount"]),
        "last_payment_date": paid_on.isoformat() if paid_on else None,
    }


@tool(
    name="list_card_bills",
    description=(
        "List the user's credit cards with what each has to pay and its bills "
        "(statements, 'faturas'), newest first. `next_payment` is what the card pays on "
        "its next due date. `current_bill` is the newest closed bill with `status` open, "
        "partial or paid, and what is still `remaining`; it is null when there is none to "
        "speak of. `bills` holds the bills the bank published: it is empty for cards added "
        "by hand, whose `current_bill` is worked out from their transactions. A bill with "
        "`status: null` is still open for purchases. Cards with the same "
        "`shared_balance_group` share one credit line and are paid together: use "
        "`shared_line_remaining` for them once, never once per card. Use this for 'how much "
        "is my card bill?', 'did I pay it?' and 'when is it due?'."
    ),
    parameters={
        "type": "object",
        "properties": {
            "account_id": {
                "type": "string",
                "format": "uuid",
                "description": "Only this card. Leave out for every open card",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 24,
                "default": 6,
                "description": "Bills per card",
            },
        },
        "additionalProperties": False,
    },
    tags=["read", "accounts"],
)
async def list_card_bills(
    *,
    session: AsyncSession,
    ctx: CallContext,
    account_id: str | None = None,
    limit: int = 6,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    wanted = parse_uuid(account_id)
    limit = max(1, min(int(limit), 24))
    accounts = await account_service.get_accounts(session, ws_id, include_closed=wanted is not None)
    if wanted is not None:
        accounts = [a for a in accounts if a["id"] == wanted]
        if not accounts:
            return {"error": "account not found"}
        if accounts[0]["type"] != "credit_card":
            return {"error": "this account is not a credit card"}

    items = []
    for card in accounts:
        if card["type"] != "credit_card":
            continue
        published = await account_service.get_credit_card_bills(
            session, card["id"], ws_id, limit=limit
        )
        bills = []
        for bill in published or []:
            settled = _bill(bill.settlement.model_dump() if bill.settlement else None)
            bills.append(
                settled
                or {
                    "due_date": bill.due_date.isoformat(),
                    "total": num(bill.total_amount),
                    "currency": bill.currency,
                    "status": None,
                }
            )
        close, due = card["next_close_date"], card["next_due_date"]
        items.append(
            {
                "account_id": str(card["id"]),
                "name": card["display_name"] or card["name"],
                "currency": card["currency"],
                "next_close_date": close.isoformat() if close else None,
                "next_due_date": due.isoformat() if due else None,
                "next_payment": num(card["open_bill_total"]),
                "current_bill": _bill(card["current_bill"]),
                "shared_balance_group": card["shared_balance_group"],
                "shared_line_remaining": num(card["line_open_bill_total"]),
                "available_credit": num(card["available_credit"]),
                "bills": bills,
            }
        )
    return {"items": items, "total": len(items)}


# --- Refunds and money paid back ---------------------------------------------


def _tx(tx: Transaction) -> dict[str, Any]:
    return {
        "id": str(tx.id),
        "description": tx.description,
        "date": tx.date.isoformat(),
        "amount": num(tx.amount),
        "currency": tx.currency,
        "type": tx.type,
        "account_id": str(tx.account_id),
    }


def _links(read: TransactionReimbursementsRead) -> dict[str, Any]:
    def side(allocations) -> list[dict[str, Any]]:
        return [
            {
                "transaction_id": str(a.transaction.id),
                "description": a.transaction.description,
                "date": a.transaction.date.isoformat(),
                "transaction_amount": num(a.transaction.amount),
                "linked_amount": num(a.amount),
                "currency": a.transaction.currency,
            }
            for a in allocations
        ]

    return {
        "paid_back_by": side(read.counterparts),
        "pays_back": side(read.anchors),
        "net_amount": num(read.net_amount),
    }


@tool(
    name="list_reimbursement_candidates",
    description=(
        "Read-only. Find transactions that could be linked as a refund or as money paid "
        "back (a store refund, friends paying their part of a dinner). Pass the expense and "
        "leave `looking_for` as 'counterparts' to find the money that came back; or pass the "
        "money that came back with `looking_for='anchors'` to find the expense it belongs "
        "to. Nearest in date first, within 30 days unless `search` or dates are given. "
        "`unallocated` is what is left of that row to link. `links` holds what the "
        "transaction is already linked to: in it, `net_amount` is what the expense really "
        "cost after the money that came back. Use it before propose_link_reimbursement."
    ),
    parameters={
        "type": "object",
        "properties": {
            "transaction_id": {"type": "string", "format": "uuid"},
            "looking_for": {
                "type": "string",
                "enum": ["counterparts", "anchors"],
                "default": "counterparts",
            },
            "search": {
                "type": "string",
                "maxLength": 200,
                "description": "Text in the description, payee or notes",
            },
            "from_date": {"type": "string", "format": "date"},
            "to_date": {"type": "string", "format": "date"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
        },
        "required": ["transaction_id"],
        "additionalProperties": False,
    },
    tags=["read", "transactions"],
)
async def list_reimbursement_candidates(
    *,
    session: AsyncSession,
    ctx: CallContext,
    transaction_id: str,
    looking_for: str = "counterparts",
    search: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    if looking_for not in ("counterparts", "anchors"):
        raise ToolInputError("looking_for must be 'counterparts' or 'anchors'")
    ws_id = await resolve_workspace_id(session, ctx)
    tx_id = parse_uuid(transaction_id)
    tx = await transaction_service.get_transaction(session, tx_id, ws_id) if tx_id else None
    if tx is None:
        return {"error": "transaction not found in this workspace"}
    candidates = await reimbursement_service.find_candidates(
        session,
        tx,
        looking_for="anchors" if looking_for == "anchors" else "counterparts",
        search=search or None,
        from_date=parse_date(from_date),
        to_date=parse_date(to_date),
        limit=max(1, min(int(limit), 50)),
    )
    # A row that could never be linked has no candidates worth offering.
    blocked = await reimbursement_service.link_block_reason(session, tx)
    return {
        "transaction": _tx(tx),
        "links": _links(await reimbursement_service.get_reimbursements(session, tx)),
        "cannot_link_because": str(blocked) if blocked else None,
        "candidates": []
        if blocked
        else [
            {
                "id": str(c.id),
                "description": c.description,
                "date": c.date.isoformat(),
                "amount": num(c.amount),
                "unallocated": num(c.unallocated),
                "currency": c.currency,
                "type": c.type,
                "account_id": str(c.account_id),
            }
            for c in candidates
        ],
    }


@tool(
    name="propose_link_reimbursement",
    description=_PROPOSAL_PREFACE
    + (
        "Link a refund, or money someone paid back, to the original expense, so reports "
        "count only what the expense really cost. Both transactions must already exist and "
        "stay as they are: create the incoming one first with propose_create_transaction if "
        "it is missing. `transaction_id` is the ORIGINAL expense and each entry of `links` "
        "is money that came back. Links the expense already has are kept; list one again to "
        "change its amount, or in `unlink` to remove it. `amount` is in the refund's own "
        "currency and defaults to as much of it as the expense still needs. The preview's "
        "`net_amount` is what the expense costs afterwards. Do not use it for transfers "
        "between the user's own accounts or for payments of a card bill."
    ),
    parameters={
        "type": "object",
        "properties": {
            "transaction_id": {
                "type": "string",
                "format": "uuid",
                "description": "The original expense that was paid back",
            },
            "links": {
                "type": "array",
                "maxItems": 50,
                "items": {
                    "type": "object",
                    "properties": {
                        "transaction_id": {
                            "type": "string",
                            "format": "uuid",
                            "description": "The refund or the payment received",
                        },
                        "amount": {
                            "type": "number",
                            "exclusiveMinimum": 0,
                            "description": "Part of it that belongs to this expense",
                        },
                    },
                    "required": ["transaction_id"],
                    "additionalProperties": False,
                },
            },
            "unlink": {
                "type": "array",
                "maxItems": 50,
                "items": {"type": "string", "format": "uuid"},
                "description": "Transactions to stop counting as paying this expense back",
            },
            "apply": _APPLY_FIELD,
        },
        "required": ["transaction_id"],
        "additionalProperties": False,
    },
    is_proposal=True,
    external_only=True,
    tags=["propose", "transactions"],
)
async def propose_link_reimbursement(
    *,
    session: AsyncSession,
    ctx: CallContext,
    transaction_id: str,
    links: list[dict[str, Any]] | None = None,
    unlink: list[str] | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    applying = _can_apply(ctx, apply)
    removed = parse_uuid_list(unlink) or []
    if not links and not removed:
        return {"error": "pass links to add or unlink to remove"}
    tx_id = parse_uuid(transaction_id)
    # Held until the commit, as the route does: two saves of one expense queue.
    tx = (
        await transaction_service.get_transaction(session, tx_id, ws_id, for_update=applying)
        if tx_id
        else None
    )
    if tx is None:
        return {"error": "transaction not found in this workspace"}

    before = await reimbursement_service.get_reimbursements(session, tx)
    amounts = {a.counterpart_id: Decimal(str(a.amount)) for a in before.counterparts}
    currencies = {a.counterpart_id: a.transaction.currency for a in before.counterparts}
    for counterpart_id in removed:
        if amounts.pop(counterpart_id, None) is None:
            return {"error": f"{counterpart_id} is not linked to this expense"}

    seen: set[uuid.UUID] = set(removed)
    for link in links or []:
        counterpart_id = parse_uuid(link.get("transaction_id"))
        if counterpart_id is None or counterpart_id in seen:
            return {"error": "each linked transaction needs an id and can appear only once"}
        seen.add(counterpart_id)
        counterpart = await transaction_service.get_transaction(session, counterpart_id, ws_id)
        if counterpart is None:
            return {"error": f"transaction {counterpart_id} not found in this workspace"}
        currencies[counterpart_id] = counterpart.currency
        amounts.pop(counterpart_id, None)
        if link.get("amount") is not None:
            amounts[counterpart_id] = parse_money(link["amount"], field="links.amount")
            continue
        used = await reimbursement_service.allocated_from(
            session, [counterpart_id], excluding_anchor_id=tx.id
        )
        amount = abs(counterpart.amount) - used.get(counterpart_id, Decimal("0"))
        if amount <= 0:
            return {"error": f"nothing is left of {counterpart.description!r} to link"}
        if {tx.currency, *(currencies[i] for i in amounts)} == {counterpart.currency}:
            needed = abs(tx.amount) - sum(amounts.values(), Decimal("0"))
            if needed <= 0:
                return {
                    "error": "this expense is already paid back in full; pass amount to link more"
                }
            amount = min(amount, needed)
        amounts[counterpart_id] = amount

    base = {
        "kind": "link_reimbursement",
        "transaction": _tx(tx),
        "previous_net_amount": num(before.net_amount),
        "unlinked_ids": [str(i) for i in removed],
        "apply_endpoint": f"PUT /api/transactions/{tx.id}/reimbursements",
    }
    # Run for real inside a savepoint, so the preview passes the same checks and
    # shows the same net as the save. A preview then takes it back.
    savepoint = await session.begin_nested()
    try:
        await reimbursement_service.replace_allocations(
            session,
            tx,
            [
                ReimbursementAllocationInput(counterpart_id=i, amount=amount)
                for i, amount in amounts.items()
            ],
        )
        after = _links(await reimbursement_service.get_reimbursements(session, tx))
    except ValueError as exc:
        await savepoint.rollback()
        return {**base, "error": str(exc)}
    preview = {
        **base,
        "paid_back_by": after["paid_back_by"],
        "net_amount": after["net_amount"],
    }
    if not applying:
        await savepoint.rollback()
        return preview
    await savepoint.commit()
    await session.commit()
    return {**preview, "applied": True}
