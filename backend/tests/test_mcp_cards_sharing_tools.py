"""Card bills, refunds and shared expenses over MCP (ADR 0104)."""
import json
import uuid
from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import func, select

import mcp_server.tools  # noqa: F401  registers the tools
from app.models.account import Account
from app.models.credit_card_bill import CreditCardBill
from app.models.group import GroupMember
from app.models.group_settlement import GroupSettlement
from app.models.reimbursement_allocation import ReimbursementAllocation
from app.models.transaction import CARD_PAYMENT, Transaction
from app.models.transaction_split import TransactionSplit
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.schemas.group import GroupCreate, GroupMemberCreate
from app.services import card_bill_status_service, group_service
from app.services._query_filters import counts_as_pnl
from mcp_server.auth import CallContext, ToolAccessDenied
from mcp_server.registry import REGISTRY, ToolInputError, call_tool

DAY = date(2026, 3, 10)


@pytest.fixture
def ctx(test_user, test_workspace) -> CallContext:
    return CallContext(user_id=test_user.id, workspace_id=test_workspace.id, external=True)


async def _run(session, ctx, tool, **kwargs):
    result = await REGISTRY[tool].handler(session=session, ctx=ctx, **kwargs)
    json.dumps(result)  # the server sends it as JSON
    return result


async def _count(session, model) -> int:
    return await session.scalar(select(func.count()).select_from(model))


async def _account(session, user, ws, name="Cash", type="checking", **extra) -> Account:
    account = Account(
        id=uuid.uuid4(), user_id=user.id, workspace_id=ws.id, name=name,
        type=type, balance=Decimal("0"), currency="BRL", **extra,
    )
    session.add(account)
    await session.commit()
    return account


async def _tx(session, account, amount, type="debit", day=DAY, **extra) -> Transaction:
    tx = Transaction(**{
        "id": uuid.uuid4(), "user_id": account.user_id, "workspace_id": account.workspace_id,
        "account_id": account.id, "description": "Row", "amount": Decimal(amount),
        "currency": "BRL", "date": day, "type": type, "source": "manual", "status": "posted",
        **extra,
    })
    session.add(tx)
    await session.commit()
    return tx


@pytest_asyncio.fixture
async def cash(session, test_user, test_workspace) -> Account:
    return await _account(session, test_user, test_workspace)


@pytest_asyncio.fixture
async def foreign(session, test_user) -> Account:
    ws = Workspace(
        id=uuid.uuid4(), name="Other", kind="personal", created_by_user_id=test_user.id,
        default_currency="BRL", locale="pt-BR",
    )
    session.add(ws)
    await session.flush()
    session.add(WorkspaceMember(id=uuid.uuid4(), workspace_id=ws.id, user_id=test_user.id, role="owner"))
    return await _account(session, test_user, ws, "Elsewhere")


# --- Card bills ---------------------------------------------------------------


@pytest_asyncio.fixture
async def card(session, test_user, test_workspace, monkeypatch) -> Account:
    monkeypatch.setattr(card_bill_status_service, "app_today", lambda: date(2026, 12, 10))
    return await _account(
        session, test_user, test_workspace, "Visa", "credit_card",
        statement_close_day=3, payment_due_day=12, display_name="My Visa",
    )


async def test_card_bills_say_what_was_paid(session, ctx, card, cash):
    for due, total in ((date(2026, 12, 12), "1000"), (date(2026, 11, 12), "300")):
        session.add(CreditCardBill(
            user_id=card.user_id, workspace_id=card.workspace_id, account_id=card.id,
            due_date=due, total_amount=Decimal(total), currency="BRL", external_id=f"b-{due}",
        ))
    await session.commit()
    await _tx(session, card, "400", "credit", date(2026, 12, 8), card_credit_kind=CARD_PAYMENT)

    result = await _run(session, ctx, "list_card_bills")
    assert result["total"] == 1  # the checking account is not a card
    item = result["items"][0]
    assert item["name"] == "My Visa"
    assert (item["current_bill"]["status"], item["current_bill"]["remaining"]) == ("partial", 600.0)
    assert [b["due_date"] for b in item["bills"]] == ["2026-12-12", "2026-11-12"]
    assert len((await _run(session, ctx, "list_card_bills", account_id=str(card.id), limit=1))["items"][0]["bills"]) == 1


async def test_card_bills_refuse_other_accounts(session, ctx, cash, foreign):
    assert "not a credit card" in (await _run(session, ctx, "list_card_bills", account_id=str(cash.id)))["error"]
    assert (await _run(session, ctx, "list_card_bills", account_id=str(foreign.id)))["error"] == "account not found"


# --- Refunds ------------------------------------------------------------------


async def test_a_refund_previews_then_links(session, ctx, cash):
    shoes = await _tx(session, cash, "200")
    refund = await _tx(session, cash, "80", "credit", date(2026, 3, 15))

    found = await _run(session, ctx, "list_reimbursement_candidates", transaction_id=str(shoes.id))
    assert [c["id"] for c in found["candidates"]] == [str(refund.id)]
    back = await _run(
        session, ctx, "list_reimbursement_candidates",
        transaction_id=str(refund.id), looking_for="anchors",
    )
    assert [c["id"] for c in back["candidates"]] == [str(shoes.id)]

    args = {"transaction_id": str(shoes.id), "links": [{"transaction_id": str(refund.id)}]}
    preview = await _run(session, ctx, "propose_link_reimbursement", **args)
    assert preview["net_amount"] == 120.0 and "applied" not in preview
    await session.commit()  # nothing of the preview may be left to save
    assert await _count(session, ReimbursementAllocation) == 0

    saved = await _run(session, ctx, "propose_link_reimbursement", **args, apply=True)
    assert saved["applied"] is True and saved["net_amount"] == 120.0
    await session.rollback()
    assert await _count(session, ReimbursementAllocation) == 1


async def test_new_links_keep_the_old_ones_and_take_what_is_needed(session, ctx, cash):
    dinner = await _tx(session, cash, "100")
    ana = await _tx(session, cash, "40", "credit")
    bob = await _tx(session, cash, "90", "credit")
    ids = [str(t.id) for t in (dinner, ana, bob)]
    for paid in ids[1:]:
        result = await _run(
            session, ctx, "propose_link_reimbursement", transaction_id=ids[0],
            links=[{"transaction_id": paid}], apply=True,
        )
    assert {p["transaction_id"]: p["linked_amount"] for p in result["paid_back_by"]} == {
        ids[1]: 40.0, ids[2]: 60.0,
    }
    gone = await _run(
        session, ctx, "propose_link_reimbursement", transaction_id=ids[0], unlink=[ids[1]], apply=True
    )
    assert [p["transaction_id"] for p in gone["paid_back_by"]] == [ids[2]]
    assert gone["net_amount"] == 40.0


async def test_links_that_would_be_wrong_are_refused(session, ctx, cash, foreign):
    expense = await _tx(session, cash, "100")
    refund = await _tx(session, cash, "30", "credit")
    other_expense = await _tx(session, cash, "10")
    elsewhere = await _tx(session, foreign, "30", "credit")

    async def link(tx, **extra):
        return await _run(
            session, ctx, "propose_link_reimbursement", transaction_id=str(expense.id),
            links=[{"transaction_id": str(tx.id), **extra}],
        )

    assert "beyond its amount" in (await link(refund, amount=31))["error"]
    assert "opposite direction" in (await link(other_expense))["error"]
    assert "not found" in (await link(elsewhere))["error"]
    with pytest.raises(ToolInputError):
        await link(refund, amount=1.234)
    assert "not linked" in (await _run(
        session, ctx, "propose_link_reimbursement", transaction_id=str(expense.id), unlink=[str(refund.id)]
    ))["error"]


# --- Sharing ------------------------------------------------------------------


@pytest_asyncio.fixture
async def group(session, test_user, test_workspace):
    made = await group_service.create_group(
        session, test_workspace.id, test_user.id, GroupCreate(name="Friends", default_currency="BRL")
    )
    people = {}
    for name, is_self in (("Me", True), ("Ana", False), ("Bob", False)):
        member = await group_service.create_member(
            session, made.id, test_workspace.id, GroupMemberCreate(name=name, is_self=is_self)
        )
        assert member is not None
        people[name] = member.id
    return made.id, people


def _equal(people, *names):
    return {"share_type": "equal", "members": [{"member_id": str(people[n])} for n in names]}


async def _shared_dinner(session, ctx, cash, group):
    gid, people = group
    dinner = await _tx(session, cash, "100")
    return dinner, await _run(
        session, ctx, "propose_split_transaction", transaction_id=str(dinner.id),
        group_id=str(gid), splits=_equal(people, "Me", "Ana", "Bob"), apply=True,
    )


async def test_an_expense_is_shared_and_unshared(session, ctx, cash, group):
    gid, people = group
    dinner = await _tx(session, cash, "100")
    args = {"transaction_id": str(dinner.id), "group_id": str(gid), "splits": _equal(people, "Me", "Ana", "Bob")}
    preview = await _run(session, ctx, "propose_split_transaction", **args)
    assert [s["share_amount"] for s in preview["shares"]] == [33.33, 33.33, 33.34]
    assert await _count(session, TransactionSplit) == 0

    assert (await _run(session, ctx, "propose_split_transaction", **args, apply=True))["applied"] is True
    stored = sorted((await session.scalars(select(TransactionSplit.share_amount))).all())
    assert stored == [Decimal("33.33"), Decimal("33.33"), Decimal("33.34")]

    again = await _run(session, ctx, "propose_split_transaction", transaction_id=str(dinner.id), remove=True, apply=True)
    assert len(again["replaces"]) == 3 and again["applied"] is True
    assert await _count(session, TransactionSplit) == 0


async def test_shares_that_do_not_add_up_are_refused(session, ctx, cash, group):
    gid, people = group
    dinner = await _tx(session, cash, "100")

    async def share(share_type, field, *values):
        members = [
            {"member_id": str(people[n]), field: v} for n, v in zip(("Me", "Ana"), values, strict=True)
        ]
        return await _run(
            session, ctx, "propose_split_transaction", transaction_id=str(dinner.id),
            group_id=str(gid), splits={"share_type": share_type, "members": members},
        )

    assert "sum" in (await share("exact", "share_amount", 60, 30))["error"]
    assert "100" in (await share("percent", "share_pct", 60, 30))["error"]
    ok = await share("percent", "share_pct", 70, 30)
    assert [s["share_amount"] for s in ok["shares"]] == [70.0, 30.0]


async def test_a_refunded_expense_cannot_be_shared(session, ctx, cash, group):
    gid, people = group
    dinner = await _tx(session, cash, "100")
    refund = await _tx(session, cash, "30", "credit")
    await _run(
        session, ctx, "propose_link_reimbursement", transaction_id=str(dinner.id),
        links=[{"transaction_id": str(refund.id)}], apply=True,
    )
    result = await _run(
        session, ctx, "propose_split_transaction", transaction_id=str(dinner.id),
        group_id=str(gid), splits=_equal(people, "Me", "Ana"),
    )
    assert "Unlink" in result["error"]


# --- Payments between members -------------------------------------------------


def _pay(group, payer, receiver, amount, **extra):
    gid, people = group
    return {
        "group_id": str(gid), "from_member_id": str(people[payer]),
        "to_member_id": str(people[receiver]), "amount": amount, "date": DAY.isoformat(), **extra,
    }


async def test_a_friend_pays_back_and_the_credit_is_shown_first(session, ctx, cash, group):
    await _shared_dinner(session, ctx, cash, group)
    args = _pay(group, "Ana", "Me", 33.33)
    preview = await _run(session, ctx, "propose_record_settlement", **args)
    assert preview["balance"] == {"with": "Ana", "currency": "BRL", "before": 33.33, "after": 0.0}
    assert preview["new_entries"] == [{"type": "credit", "account_name": "Cash", "in_books_of": "the user"}]
    assert await _count(session, GroupSettlement) == 0

    saved = await _run(session, ctx, "propose_record_settlement", **args, apply=True)
    assert saved["applied"] is True
    assert await _count(session, Transaction) == 2

    repeat = await _run(session, ctx, "propose_record_settlement", **args, apply=True)
    assert "may already be in Securo" in repeat["error"]
    assert await _count(session, GroupSettlement) == 1

    delete = {"group_id": args["group_id"], "settlement_id": saved["id"]}
    shown = await _run(session, ctx, "propose_delete_settlement", **delete)
    assert [t["amount"] for t in shown["deleted_transactions"]] == [33.33]
    assert await _count(session, GroupSettlement) == 1
    assert (await _run(session, ctx, "propose_delete_settlement", **delete, apply=True))["applied"] is True
    assert (await _count(session, GroupSettlement), await _count(session, Transaction)) == (0, 1)


async def test_the_credit_the_bank_brought_is_linked_not_repeated(session, ctx, cash, group):
    pix = await _tx(session, cash, "50", "credit", date(2026, 3, 11), source="sync")
    pix_id = str(pix.id)
    args = _pay(group, "Ana", "Me", 50)
    refused = await _run(session, ctx, "propose_record_settlement", **args, apply=True)
    assert [t["id"] for t in refused["matching_transactions"]] == [pix_id]
    assert "link the matching transaction" in refused["error"]
    assert await _count(session, GroupSettlement) == 0

    saved = await _run(
        session, ctx, "propose_record_settlement", **args, receiver_transaction_id=pix_id, apply=True
    )
    assert saved["applied"] is True and saved["new_entries"] == []
    assert await _count(session, Transaction) == 1

    gone = await _run(
        session, ctx, "propose_delete_settlement",
        group_id=args["group_id"], settlement_id=saved["id"], apply=True,
    )
    assert gone["deleted_transactions"] == [] and await _count(session, Transaction) == 1


async def test_paying_a_friend_adds_an_entry_only_when_asked(session, ctx, cash, group):
    cash_id = str(cash.id)
    plain = await _run(session, ctx, "propose_record_settlement", **_pay(group, "Me", "Ana", 20), apply=True)
    assert plain["new_entries"] == [] and await _count(session, Transaction) == 0
    booked = await _run(
        session, ctx, "propose_record_settlement",
        **_pay(group, "Me", "Ana", 25, account_id=cash_id), apply=True,
    )
    assert booked["new_entries"] == [{"type": "debit", "account_name": "Cash"}]
    assert (await session.scalars(select(Transaction.type))).all() == ["debit"]


async def test_linking_the_banks_debit_warns_that_reports_count_it(session, ctx, cash, group):
    paid = await _tx(session, cash, "25", source="sync")
    args = _pay(group, "Me", "Ana", 25, transaction_id=str(paid.id))
    counted = select(Transaction.id).where(counts_as_pnl(Transaction.category_id))
    assert (await session.scalars(counted)).all() == [paid.id]
    assert "exclude_from_pnl" in (await _run(session, ctx, "propose_record_settlement", **args))["warning"]
    paid.exclude_from_pnl = True
    await session.commit()
    saved = await _run(session, ctx, "propose_record_settlement", **args, apply=True)
    assert saved["applied"] is True and "warning" not in saved
    assert await _count(session, Transaction) == 1


async def test_someone_elses_payment_cannot_touch_the_users_accounts(session, ctx, cash, group):
    cash_id = str(cash.id)
    for extra in ({"account_id": cash_id}, {"receiver_account_id": cash_id}):
        result = await _run(session, ctx, "propose_record_settlement", **_pay(group, "Ana", "Bob", 20, **extra))
        assert "only for a payment the user" in result["error"]


async def test_payment_input_is_checked(session, ctx, cash, foreign, group):
    foreign_id = str(foreign.id)
    assert "different members" in (await _run(
        session, ctx, "propose_record_settlement", **_pay(group, "Me", "Me", 5)))["error"]
    assert (await _run(session, ctx, "propose_record_settlement", **_pay(
        group, "Me", "Ana", 5, account_id=foreign_id)))["error"] == "account not found"
    assert "unsupported currency" in (await _run(session, ctx, "propose_record_settlement", **_pay(
        group, "Me", "Ana", 5, currency="ZZZ")))["error"]


async def test_a_linked_friends_account_is_not_named(session, ctx, cash, group, test_workspace):
    gid, people = group
    friend = User(
        id=uuid.uuid4(), email="friend@example.com", hashed_password="x",
        is_active=True, is_superuser=False, is_verified=True,
    )
    session.add(friend)
    await session.flush()
    session.add(WorkspaceMember(
        id=uuid.uuid4(), workspace_id=test_workspace.id, user_id=friend.id, role="editor"))
    await _account(session, friend, test_workspace, "Secret savings")
    ana = await session.get(GroupMember, people["Ana"])
    assert ana is not None
    ana.linked_user_id = friend.id
    await session.commit()
    preview = await _run(session, ctx, "propose_record_settlement", **_pay(group, "Me", "Ana", 5))
    assert preview["new_entries"] == [{"type": "credit", "account_name": None, "in_books_of": "Ana"}]
    assert "Secret" not in str(preview)


async def test_viewers_and_workspaces_without_the_module_are_refused(
    session, ctx, cash, group, test_user, test_workspace
):
    args = _pay(group, "Me", "Ana", 5)
    member = await session.scalar(select(WorkspaceMember).where(
        WorkspaceMember.workspace_id == test_workspace.id, WorkspaceMember.user_id == test_user.id))
    assert member is not None
    member.role = "viewer"
    await session.commit()
    assert "error" not in await call_tool(session, ctx, "propose_record_settlement", args)
    with pytest.raises(ToolAccessDenied, match="read-only"):
        await call_tool(session, ctx, "propose_record_settlement", {**args, "apply": True})
    from app.services.module_service import ModuleId
    from mcp_server.tool_modules import TOOL_MODULES

    for name in ("propose_split_transaction", "propose_record_settlement", "propose_delete_settlement"):
        assert TOOL_MODULES[name] is ModuleId.SPLIT_GROUPS
