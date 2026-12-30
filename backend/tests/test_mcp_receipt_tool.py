"""propose_save_receipt: one receipt, one expense, divided across categories."""
import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import func, select

import mcp_server.tools  # noqa: F401  registers the tools
from app.models.account import Account
from app.models.category import Category
from app.models.transaction import Transaction
from app.services import transaction_service
from mcp_server.auth import CallContext
from mcp_server.registry import REGISTRY, ToolInputError

DAY = date(2026, 3, 10)


@pytest.fixture
def ctx(test_user, test_workspace) -> CallContext:
    return CallContext(user_id=test_user.id, workspace_id=test_workspace.id, external=True)


@pytest_asyncio.fixture
async def cash(session, test_user, test_workspace) -> Account:
    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Cash", type="checking", balance=Decimal("0"), currency="BRL",
    )
    session.add(account)
    await session.commit()
    return account


@pytest_asyncio.fixture
async def cats(session, test_user, test_workspace) -> dict[str, Category]:
    rows = {
        name: Category(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            name=f"Receipt {name}", icon="tag", color="#123456",
        )
        for name in ("food", "home")
    }
    session.add_all(rows.values())
    await session.commit()
    return rows


async def _save(session, ctx, account=None, **kwargs):
    args = {"merchant": "Market X", "date": DAY.isoformat(), **kwargs}
    if account is not None:
        args["account_id"] = str(account.id)
    return await REGISTRY["propose_save_receipt"].handler(session=session, ctx=ctx, **args)


def _item(description, amount, category=None, new=None):
    item = {"description": description, "amount": amount}
    if category is not None:
        item["category_id"] = str(category.id)
    if new is not None:
        item["new_category"] = {"name": new}
    return item


async def _count(session, model, ws) -> int:
    return await session.scalar(
        select(func.count()).select_from(model).where(model.workspace_id == ws.id)
    )


async def _load(session, tx_id, ws) -> Transaction:
    tx = await transaction_service.get_transaction(session, uuid.UUID(str(tx_id)), ws.id)
    assert tx is not None
    await session.refresh(tx, ["category_lines"])
    return tx


async def _expense(session, user, ws, account, amount="30.00", day=DAY, tx_type="debit") -> Transaction:
    tx = Transaction(
        id=uuid.uuid4(), user_id=user.id, workspace_id=ws.id, account_id=account.id,
        description="MARKET X 123", amount=Decimal(amount), date=day, effective_date=day,
        type=tx_type, source="sync", currency="BRL",
    )
    session.add(tx)
    await session.commit()
    return tx


async def test_a_receipt_becomes_one_expense_divided_by_category(
    session, ctx, cash, cats, test_workspace
):
    items = [
        _item("rice", 10.10, cats["food"]),
        _item("soap #2", 5.05, cats["home"]),
        _item("milk", 4.90, cats["food"]),
        _item("dog food", 9.95, new="Pet food"),
    ]
    before = await _count(session, Category, test_workspace)
    preview = await _save(session, ctx, cash, total=30, items=items)

    assert "applied" not in preview and "error" not in preview
    assert [(c["category_name"], c["amount"], c["is_new"]) for c in preview["proposed"]["categories"]] == [
        ("Receipt food", 15.0, False), ("Receipt home", 5.05, False), ("Pet food", 9.95, True),
    ]
    assert await _count(session, Transaction, test_workspace) == 0
    assert await _count(session, Category, test_workspace) == before

    saved = await _save(session, ctx, cash, total=30, items=items, apply=True)
    assert saved["applied"] is True
    assert await _count(session, Transaction, test_workspace) == 1
    assert await _count(session, Category, test_workspace) == before + 1
    tx = await _load(session, saved["id"], test_workspace)
    assert (tx.amount, tx.type, tx.date, tx.category_id) == (Decimal("30.00"), "debit", DAY, None)
    assert tx.is_paid is True
    assert [line.amount for line in tx.category_lines] == [
        Decimal("15.00"), Decimal("5.05"), Decimal("9.95"),
    ]
    assert [line.notes for line in tx.category_lines] == ["rice, milk", "soap 2", "dog food"]


async def test_one_category_is_a_plain_expense(session, ctx, cash, cats, test_workspace):
    saved = await _save(
        session, ctx, cash, total=7,
        items=[_item("rice", 3, cats["food"]), _item("milk", 4, cats["food"])], apply=True,
    )
    tx = await _load(session, saved["id"], test_workspace)
    assert tx.category_id == cats["food"].id
    assert not tx.has_category_lines
    assert tx.notes == "rice, milk"


async def test_a_new_category_with_a_known_name_reuses_it(session, ctx, cash, cats, test_workspace):
    before = await _count(session, Category, test_workspace)
    items = [_item("rice", 3, cats["food"]), _item("milk", 4, new=" receipt FOOD ")]
    saved = await _save(session, ctx, cash, total=7, items=items, apply=True)
    assert len(saved["proposed"]["categories"]) == 1
    assert await _count(session, Category, test_workspace) == before


@pytest.mark.parametrize(
    ("total", "adjustments"),
    [
        (10.01, [{"label": "Tax", "amount": 0.02}]),
        (8.99, [{"label": "Tax", "amount": 0.5}, {"label": "Coupon", "amount": -1.5}]),
    ],
)
async def test_tax_and_discounts_are_spread_to_the_cent(
    session, ctx, cash, cats, test_workspace, total, adjustments
):
    items = [_item("a", 3.33, cats["food"]), _item("b", 6.66, cats["home"])]
    saved = await _save(
        session, ctx, cash, total=total, items=items, adjustments=adjustments, apply=True
    )
    tx = await _load(session, saved["id"], test_workspace)
    amounts = [line.amount for line in tx.category_lines]
    assert sum(amounts) == tx.amount == Decimal(str(total))
    assert abs(amounts[1] - 2 * amounts[0]) <= Decimal("0.02")


async def test_a_receipt_that_does_not_add_up_is_refused(session, ctx, cash, cats, test_workspace):
    with pytest.raises(ToolInputError, match="difference 1.00"):
        await _save(session, ctx, cash, total=11, items=[_item("a", 10, cats["food"])], apply=True)
    assert await _count(session, Transaction, test_workspace) == 0


@pytest.mark.parametrize("amount", [0, -1, 1.005, "x", float("nan"), True, None])
async def test_bad_item_amounts_are_refused(session, ctx, cash, cats, amount):
    with pytest.raises(ToolInputError, match=r"items\[1\]\.amount"):
        await _save(session, ctx, cash, total=1, items=[_item("a", amount, cats["food"])])


async def test_an_item_needs_exactly_one_kind_of_category(session, ctx, cash, cats):
    for item in (_item("a", 1), _item("a", 1, cats["food"], new="Other")):
        with pytest.raises(ToolInputError, match="either category_id or new_category"):
            await _save(session, ctx, cash, total=1, items=[item])


@pytest.mark.parametrize("flag", ["is_hidden", "is_ignored"])
async def test_a_hidden_or_ignored_category_is_refused(session, ctx, cash, cats, flag):
    setattr(cats["food"], flag, True)
    await session.commit()
    with pytest.raises(ToolInputError, match="hidden or ignored"):
        await _save(session, ctx, cash, total=1, items=[_item("a", 1, cats["food"])])


async def test_a_likely_duplicate_blocks_saving_until_the_user_decides(
    session, ctx, cash, cats, test_user, test_workspace
):
    items = [_item("a", 10, cats["food"]), _item("b", 20, cats["home"])]
    bank = await _expense(session, test_user, test_workspace, cash, day=DAY + timedelta(days=4))
    await _expense(session, test_user, test_workspace, cash, day=DAY + timedelta(days=11))
    await _expense(session, test_user, test_workspace, cash, tx_type="credit")

    refused = await _save(session, ctx, cash, total=30, items=items, apply=True)
    assert [d["id"] for d in refused["possible_duplicates"]] == [str(bank.id)]
    assert "applied" not in refused and "already be in Securo" in refused["error"]
    assert await _count(session, Transaction, test_workspace) == 3

    # The same purchase: the bank's row is divided and nothing is added.
    divided = await _save(
        session, ctx, total=30, items=items, transaction_id=str(bank.id), apply=True
    )
    assert divided["applied"] is True and divided["id"] == str(bank.id)
    assert await _count(session, Transaction, test_workspace) == 3
    tx = await _load(session, bank.id, test_workspace)
    assert [line.amount for line in tx.category_lines] == [Decimal("10.00"), Decimal("20.00")]
    assert (tx.description, tx.date) == ("MARKET X 123", DAY + timedelta(days=4))

    another = await _save(
        session, ctx, cash, total=30, items=items, allow_duplicate=True, apply=True
    )
    assert another["applied"] is True
    assert await _count(session, Transaction, test_workspace) == 4


async def test_sending_the_same_receipt_twice_saves_it_once(session, ctx, cash, cats, test_workspace):
    items = [_item("a", 5, cats["food"])]
    assert (await _save(session, ctx, cash, total=5, items=items, apply=True))["applied"] is True
    assert "error" in await _save(session, ctx, cash, total=5, items=items, apply=True)
    assert await _count(session, Transaction, test_workspace) == 1


async def test_an_existing_expense_must_match_the_receipt(
    session, ctx, cash, cats, test_user, test_workspace
):
    items = [_item("a", 10, cats["food"])]
    other_amount = await _expense(session, test_user, test_workspace, cash, amount="11.00")
    income = await _expense(session, test_user, test_workspace, cash, amount="10.00", tx_type="credit")
    for tx, message in ((other_amount, "same purchase"), (income, "must be an expense")):
        result = await _save(session, ctx, total=10, items=items, transaction_id=str(tx.id))
        assert message in result["error"]


async def test_a_failed_save_leaves_no_new_category(
    session, ctx, cash, cats, test_workspace, monkeypatch
):
    async def refuse(*args, **kwargs):
        raise ValueError("refused by the service")

    monkeypatch.setattr(transaction_service, "create_transaction", refuse)
    ws_id = test_workspace.id
    before = await _count(session, Category, test_workspace)
    result = await _save(
        session, ctx, cash, total=3, items=[_item("a", 3, new="Stray")], apply=True
    )
    assert result["error"] == "refused by the service"
    after = await session.scalar(
        select(func.count()).select_from(Category).where(Category.workspace_id == ws_id)
    )
    assert after == before


async def test_the_paying_account_is_required_and_belongs_to_the_workspace(session, ctx, cats):
    items = [_item("a", 1, cats["food"])]
    assert "account_id is required" in (await _save(session, ctx, total=1, items=items))["error"]
    unknown = await _save(session, ctx, total=1, items=items, account_id=str(uuid.uuid4()))
    assert unknown["error"] == "account not found"
