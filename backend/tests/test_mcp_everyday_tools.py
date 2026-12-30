"""Batch entries, deletions, transfers and category upkeep, plus who is
offered the external-only tools (ADR 0104)."""
import uuid
from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import func, select

import mcp_server.tools  # noqa: F401  registers the tools
from app.models.account import Account
from app.models.category import Category
from app.models.transaction import Transaction
from app.models.workspace import Workspace, WorkspaceMember
from mcp_server.auth import CallContext, ToolAccessDenied
from mcp_server.main import INSTRUCTIONS
from mcp_server.registry import REGISTRY, ToolInputError, call_tool, list_tools

DAY = "2026-03-10"
EXTERNAL_ONLY = {
    "propose_save_receipt",
    "propose_create_transactions",
    "propose_delete_transactions",
    "propose_create_transfer",
    "propose_update_category",
    "propose_delete_category",
    "propose_link_reimbursement",
    "propose_split_transaction",
    "propose_record_settlement",
    "propose_delete_settlement",
    "propose_record_asset_trade",
    "propose_record_asset_income",
    "propose_link_asset_income",
}


@pytest.fixture
def ctx(test_user, test_workspace) -> CallContext:
    return CallContext(user_id=test_user.id, workspace_id=test_workspace.id, external=True)


async def _account(session, user, ws, name, currency="BRL") -> Account:
    account = Account(
        id=uuid.uuid4(), user_id=user.id, workspace_id=ws.id, name=name,
        type="checking", balance=Decimal("0"), currency=currency,
    )
    session.add(account)
    await session.commit()
    return account


@pytest_asyncio.fixture
async def cash(session, test_user, test_workspace) -> Account:
    return await _account(session, test_user, test_workspace, "Cash")


@pytest_asyncio.fixture
async def savings(session, test_user, test_workspace) -> Account:
    return await _account(session, test_user, test_workspace, "Savings")


@pytest_asyncio.fixture
async def foreign(session, test_user) -> Account:
    """An account of the same user in another workspace."""
    ws = Workspace(
        id=uuid.uuid4(), name="Other", kind="personal", created_by_user_id=test_user.id,
        default_currency="BRL", locale="pt-BR",
    )
    session.add(ws)
    await session.flush()
    session.add(WorkspaceMember(id=uuid.uuid4(), workspace_id=ws.id, user_id=test_user.id, role="owner"))
    return await _account(session, test_user, ws, "Elsewhere")


async def _category(session, user, ws, name) -> Category:
    category = Category(
        id=uuid.uuid4(), user_id=user.id, workspace_id=ws.id, name=name, icon="tag", color="#123456"
    )
    session.add(category)
    await session.commit()
    return category


async def _run(session, ctx, tool, **kwargs):
    return await REGISTRY[tool].handler(session=session, ctx=ctx, **kwargs)


async def _count(session, model=Transaction) -> int:
    return await session.scalar(select(func.count()).select_from(model))


def _row(account, amount=5, **extra):
    return {
        "description": "Lunch", "amount": amount, "type": "debit",
        "account_id": str(account.id), "date": DAY, **extra,
    }


# --- Who is offered what ------------------------------------------------------


def test_only_external_tokens_are_offered_these_tools():
    inside = {t["name"] for t in list_tools()}
    outside = {t["name"] for t in list_tools(external=True)}
    assert outside - inside == EXTERNAL_ONLY
    assert inside <= outside


async def test_the_in_app_runtime_cannot_call_them(session, test_user, test_workspace):
    inside = CallContext(user_id=test_user.id, workspace_id=test_workspace.id)
    for name in EXTERNAL_ONLY:
        with pytest.raises(ToolAccessDenied, match="external"):
            await call_tool(session, inside, name, {})


async def test_a_viewer_previews_but_cannot_apply(session, ctx, cash, test_user, test_workspace):
    member = await session.scalar(
        select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == test_workspace.id,
            WorkspaceMember.user_id == test_user.id,
        )
    )
    member.role = "viewer"
    await session.commit()
    args = {"transactions": [_row(cash)]}
    assert (await call_tool(session, ctx, "propose_create_transactions", args))["count"] == 1
    with pytest.raises(ToolAccessDenied, match="read-only"):
        await call_tool(session, ctx, "propose_create_transactions", {**args, "apply": True})
    assert await _count(session) == 0


def test_destructive_tools_are_not_marked_additive():
    hints = {t["name"]: t["annotations"] for t in list_tools(external=True)}
    for name in ("propose_delete_transactions", "propose_delete_category",
                 "propose_update_category", "propose_save_receipt",
                 "propose_link_reimbursement", "propose_split_transaction",
                 "propose_delete_settlement", "propose_record_asset_trade",
                 "propose_link_asset_income"):
        assert "destructiveHint" not in hints[name]


def test_instructions_fit_what_claude_code_reads():
    assert len(INSTRUCTIONS) <= 4096
    assert "propose_save_receipt" in INSTRUCTIONS


# --- Batch --------------------------------------------------------------------


async def test_a_batch_previews_then_saves_every_row(session, ctx, cash):
    rows = [_row(cash, 5.5), _row(cash, 7), _row(cash, 100, type="credit")]
    preview = await _run(session, ctx, "propose_create_transactions", transactions=rows)
    assert preview["totals"] == [
        {"currency": "BRL", "type": "debit", "amount": 12.5},
        {"currency": "BRL", "type": "credit", "amount": 100.0},
    ]
    assert await _count(session) == 0
    saved = await _run(session, ctx, "propose_create_transactions", transactions=rows, apply=True)
    assert saved["created_count"] == 3 and "error" not in saved
    assert await _count(session) == 3


async def test_one_bad_row_refuses_the_batch(session, ctx, cash, foreign):
    rows = [_row(cash), _row(foreign), _row(cash, 1.234), _row(cash, category_id=str(uuid.uuid4()))]
    result = await _run(session, ctx, "propose_create_transactions", transactions=rows, apply=True)
    assert [e["index"] for e in result["errors"]] == [1, 2, 3]
    assert await _count(session) == 0


async def test_a_repeated_batch_is_not_saved_twice(session, ctx, cash):
    args = {"transactions": [_row(cash)], "apply": True}
    assert (await _run(session, ctx, "propose_create_transactions", **args))["applied"] is True
    again = await _run(session, ctx, "propose_create_transactions", **args)
    assert "may already be in Securo" in again["error"]
    assert await _count(session) == 1
    await _run(session, ctx, "propose_create_transactions", **args, allow_duplicates=True)
    assert await _count(session) == 2


async def test_batch_size_is_bounded(session, ctx, cash):
    for rows in ([], [_row(cash)] * 51):
        with pytest.raises(ToolInputError):
            await _run(session, ctx, "propose_create_transactions", transactions=rows)


# --- Transfers and deleting ---------------------------------------------------


async def test_a_transfer_writes_both_sides_and_deletes_as_a_pair(session, ctx, cash, savings):
    args = {
        "from_account_id": str(cash.id), "to_account_id": str(savings.id),
        "amount": 50, "date": DAY, "description": "To savings",
    }
    assert "applied" not in await _run(session, ctx, "propose_create_transfer", **args)
    assert await _count(session) == 0
    saved = await _run(session, ctx, "propose_create_transfer", **args, apply=True)
    assert saved["applied"] is True and await _count(session) == 2

    one = {"transaction_ids": saved["transaction_ids"][:1]}
    preview = await _run(session, ctx, "propose_delete_transactions", **one)
    assert preview["affected_count"] == 2
    assert [row["id"] for row in preview["also_deleted"]] == saved["transaction_ids"][1:]
    assert await _count(session) == 2
    gone = await _run(session, ctx, "propose_delete_transactions", **one, apply=True)
    assert gone["deleted_count"] == 2 and await _count(session) == 0


async def test_transfer_refusals(session, ctx, cash, savings, foreign):
    base = {"amount": 5, "description": "x", "from_account_id": str(cash.id)}
    same = await _run(session, ctx, "propose_create_transfer", **base, to_account_id=str(cash.id))
    other = await _run(session, ctx, "propose_create_transfer", **base, to_account_id=str(foreign.id))
    typed = await _run(
        session, ctx, "propose_create_transfer", **base,
        to_account_id=str(savings.id), destination_amount=6,
    )
    assert "same account" in same["error"]
    assert other["error"] == "destination account not found"
    assert "different currencies" in typed["error"]


async def test_an_unknown_id_stops_the_whole_delete(session, ctx, cash, foreign, test_user):
    await _run(session, ctx, "propose_create_transactions", transactions=[_row(cash)], apply=True)
    mine = await session.scalar(select(Transaction.id))
    theirs = Transaction(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=foreign.workspace_id,
        account_id=foreign.id, description="x", amount=Decimal("1"), date=date(2026, 3, 1),
        effective_date=date(2026, 3, 1), type="debit", source="manual", currency="BRL",
    )
    session.add(theirs)
    await session.commit()
    result = await _run(
        session, ctx, "propose_delete_transactions",
        transaction_ids=[str(mine), str(theirs.id)], apply=True,
    )
    assert result["missing_ids"] == [str(theirs.id)]
    assert await _count(session) == 2


@pytest.mark.parametrize(("scope", "left"), [("this", 2), ("future", 1), ("all", 0)])
async def test_installments_are_listed_and_deleted_by_scope(
    session, ctx, cash, test_user, test_workspace, scope, left
):
    series = uuid.uuid4()
    rows = [
        Transaction(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            account_id=cash.id, description="TV", amount=Decimal("10"),
            date=date(2026, month, 1), effective_date=date(2026, month, 1), type="debit",
            source="manual", currency="BRL", installment_series_id=series,
            installment_number=month, total_installments=3,
        )
        for month in (1, 2, 3)
    ]
    session.add_all(rows)
    await session.commit()
    args = {"transaction_ids": [str(rows[1].id)], "installments": scope}
    preview = await _run(session, ctx, "propose_delete_transactions", **args)
    assert preview["affected_count"] == 3 - left
    await _run(session, ctx, "propose_delete_transactions", **args, apply=True)
    assert await _count(session) == left


# --- Categories ---------------------------------------------------------------


async def test_a_category_is_renamed_after_a_preview(session, ctx, test_user, test_workspace):
    category = await _category(session, test_user, test_workspace, "Fod")
    await _category(session, test_user, test_workspace, "Taken")
    args = {"category_id": str(category.id)}
    preview = await _run(session, ctx, "propose_update_category", **args, name="Food out")
    assert preview["changes"] == {"name": "Food out"}
    await session.refresh(category)
    assert category.name == "Fod"
    taken = await _run(session, ctx, "propose_update_category", **args, name="taken", apply=True)
    assert "already exists" in taken["error"]
    same = await _run(session, ctx, "propose_update_category", **args, name="Fod")
    assert same["error"] == "nothing to change"
    await _run(session, ctx, "propose_update_category", **args, name="Food out", apply=True)
    await session.refresh(category)
    assert category.name == "Food out"


async def test_a_category_in_use_needs_a_destination(session, ctx, cash, test_user, test_workspace):
    old = await _category(session, test_user, test_workspace, "Old")
    new = await _category(session, test_user, test_workspace, "New")
    old_id, new_id = old.id, new.id
    await _run(
        session, ctx, "propose_create_transactions",
        transactions=[_row(cash, category_id=str(old_id))], apply=True,
    )
    args = {"category_id": str(old_id), "apply": True}
    refused = await _run(session, ctx, "propose_delete_category", **args)
    assert refused["in_use"]["transactions"] == 1 and "required" in refused["error"]
    done = await _run(session, ctx, "propose_delete_category", **args, move_to_category_id=str(new_id))
    assert done["applied"] is True
    assert await session.scalar(select(Transaction.category_id)) == new_id
    assert await session.scalar(select(Category.id).where(Category.id == old_id)) is None
