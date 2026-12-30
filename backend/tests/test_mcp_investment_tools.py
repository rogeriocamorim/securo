"""Trades, payouts and investment income over MCP (ADR 0104)."""
import json
import uuid
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import func, select

import mcp_server.tools  # noqa: F401  registers the tools
from app.core.app_clock import app_today
from app.models.account import Account
from app.models.asset import Asset
from app.models.asset_group import AssetGroup
from app.models.asset_income import AssetIncome
from app.models.asset_transaction import AssetTransaction
from app.models.transaction import Transaction
from app.models.workspace import Workspace, WorkspaceMember
from app.services import asset_transaction_service
from app.services.module_service import ModuleId
from mcp_server.auth import CallContext
from mcp_server.registry import REGISTRY, ToolInputError
from mcp_server.tool_modules import TOOL_MODULES
from mcp_server.tools import investments

DAY = "2026-03-10"
TRADE, INCOME, LINK, SUMMARY = (
    "propose_record_asset_trade", "propose_record_asset_income",
    "propose_link_asset_income", "get_asset_income_summary",
)


@pytest.fixture
def ctx(test_user, test_workspace) -> CallContext:
    return CallContext(user_id=test_user.id, workspace_id=test_workspace.id, external=True)


@pytest.fixture(autouse=True)
def market(monkeypatch):
    """No test here may reach the market data provider."""
    quotes = {"MSFT": SimpleNamespace(
        name="Microsoft", price=400, currency="USD", quote_type="EQUITY", exchange="NMS", logo_url=None,
    )}

    class Provider:
        async def get_quote(self, symbol):
            return quotes.get(symbol)

    for module in (investments, asset_transaction_service):
        monkeypatch.setattr(module, "get_market_price_provider", lambda: Provider())


async def _run(session, ctx, tool, **kwargs):
    result = await REGISTRY[tool].handler(session=session, ctx=ctx, **kwargs)
    json.dumps(result)  # the server sends it as JSON
    return result


async def _count(session, model) -> int:
    return await session.scalar(select(func.count()).select_from(model))


async def _asset(session, user, ws_id, name="Acme", **extra) -> Asset:
    asset = Asset(**{
        "id": uuid.uuid4(), "user_id": user.id, "workspace_id": ws_id, "name": name,
        "type": "stock", "currency": "BRL", "valuation_method": "market_price",
        "ticker": "ACME3.SA", "last_price": Decimal("30"), "position": 0, **extra,
    })
    session.add(asset)
    await session.commit()
    return asset


@pytest_asyncio.fixture
async def acme(session, test_user, test_workspace) -> Asset:
    return await _asset(session, test_user, test_workspace.id)


@pytest_asyncio.fixture
async def beta(session, test_user, test_workspace) -> Asset:
    return await _asset(session, test_user, test_workspace.id, "Beta", ticker="BETA11.SA")


@pytest_asyncio.fixture
async def broker(session, test_user, test_workspace) -> Account:
    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Broker",
        type="checking", balance=Decimal("0"), currency="BRL",
    )
    session.add(account)
    await session.commit()
    return account


async def _credit(session, account, amount, **extra) -> str:
    tx = Transaction(**{
        "id": uuid.uuid4(), "user_id": account.user_id, "workspace_id": account.workspace_id,
        "account_id": account.id, "description": "DIVIDENDO", "amount": Decimal(amount),
        "currency": "BRL", "date": date(2026, 3, 11), "type": "credit", "source": "sync",
        "status": "posted", **extra,
    })
    session.add(tx)
    await session.commit()
    return str(tx.id)


def _buy(asset, quantity=10, price=20, day=DAY, **extra):
    return {"kind": "buy", "asset_id": str(asset.id), "quantity": quantity, "price": price, "date": day, **extra}


def test_the_tools_belong_to_the_assets_module():
    for name in (TRADE, INCOME, LINK, SUMMARY):
        assert TOOL_MODULES[name] is ModuleId.ASSETS
    assert not REGISTRY[SUMMARY].external_only


# --- Trades -------------------------------------------------------------------


async def test_a_buy_previews_the_position_the_save_leaves(session, ctx, acme):
    acme_id = acme.id
    first = await _run(session, ctx, TRADE, **_buy(acme, fee=1.5))
    assert first["trade"]["total"] == 201.5 and "warning" not in first
    assert await _count(session, AssetTransaction) == 0
    args = _buy(acme)
    assert (await _run(session, ctx, TRADE, **args, apply=True))["applied"] is True

    sell = {**args, "kind": "sell", "quantity": 4, "price": 25, "date": "2026-04-10"}
    saved = await _run(session, ctx, TRADE, **sell, apply=True)
    assert saved["position_after"] == {
        "units": 6.0, "average_price": 20.0, "cost_basis": 120.0, "realized_gain": 20.0,
    }
    stored = await session.get(Asset, acme_id, populate_existing=True)
    assert (stored.units, stored.average_price, stored.realized_gain) == (6, 20, 20)

    split = {"kind": "split", "asset_id": args["asset_id"], "old_units": 1, "new_units": 2, "date": "2026-05-10"}
    after = await _run(session, ctx, TRADE, **split, apply=True)
    assert (after["position_after"]["units"], after["position_after"]["average_price"]) == (12.0, 10.0)


async def test_wrong_trades_are_refused(session, ctx, acme, test_user):
    other = Workspace(
        id=uuid.uuid4(), name="Other", kind="personal", created_by_user_id=test_user.id,
        default_currency="BRL", locale="pt-BR",
    )
    session.add(other)
    await session.flush()
    session.add(WorkspaceMember(id=uuid.uuid4(), workspace_id=other.id, user_id=test_user.id, role="owner"))
    foreign = await _asset(session, test_user, other.id)
    house = await _asset(session, test_user, acme.workspace_id, "House", valuation_method="manual", ticker=None)
    tomorrow = (app_today() + timedelta(days=1)).isoformat()
    for args, message in (
        ({**_buy(acme), "kind": "sell"}, "only 0 held"),
        (_buy(acme, currency="USD"), "in BRL"),
        (_buy(acme, day=tomorrow), "in the future"),
        (_buy(foreign), "not found"),
        (_buy(house), "not tracked by trades"),
        ({**_buy(acme), "price": None}, "required"),
        ({**_buy(acme), "ticker": "MSFT"}, "either asset_id or ticker"),
        ({"kind": "split", "asset_id": str(acme.id), "date": DAY, "old_units": 1, "new_units": 2}, "No units"),
    ):
        assert message in (await _run(session, ctx, TRADE, **args, apply=True))["error"]
    with pytest.raises(ToolInputError):
        await _run(session, ctx, TRADE, **_buy(acme, quantity=-1))
    assert await _count(session, AssetTransaction) == 0


async def test_an_equal_trade_needs_the_users_word(session, ctx, acme):
    args = _buy(acme)
    await _run(session, ctx, TRADE, **args, apply=True)
    again = await _run(session, ctx, TRADE, **{**args, "date": "2026-03-12"}, apply=True)
    assert "already recorded" in again["error"] and len(again["possible_duplicates"]) == 1
    await _run(session, ctx, TRADE, **args, allow_duplicate=True, apply=True)
    assert await _count(session, AssetTransaction) == 2


async def test_units_no_trade_accounts_for_are_warned_about(session, ctx, test_user, test_workspace):
    typed = await _asset(session, test_user, test_workspace.id, units=Decimal("100"))
    preview = await _run(session, ctx, TRADE, **_buy(typed))
    assert (preview["position_before"]["units"], preview["position_after"]["units"]) == (100.0, 10.0)
    assert "100.0 units that no trade accounts for" in preview["warning"]


async def test_a_first_buy_by_ticker_creates_the_holding(session, ctx):
    args = {"kind": "buy", "ticker": "msft", "quantity": 0.5, "price": 410, "date": DAY}
    preview = await _run(session, ctx, TRADE, **args)
    assert preview["creates_holding"] is True and preview["asset"]["currency"] == "USD"
    assert await _count(session, Asset) == 0
    saved = await _run(session, ctx, TRADE, **args, apply=True)
    asset = await session.get(Asset, uuid.UUID(saved["asset_id"]))
    assert (asset.name, asset.units, asset.average_price) == ("Microsoft", Decimal("0.5"), 410)
    assert "no market price" in (await _run(session, ctx, TRADE, **{**args, "ticker": "NOPE"}))["error"]


async def test_a_ticker_already_held_never_opens_a_second_holding(session, ctx, test_user, test_workspace):
    wallet = AssetGroup(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Broker A")
    session.add(wallet)
    await session.commit()
    held = await _asset(session, test_user, test_workspace.id, ticker="MSFT", currency="USD", group_id=wallet.id)
    held_id = str(held.id)
    args = {"kind": "buy", "ticker": "MSFT", "quantity": 1, "price": 410, "date": DAY}
    saved = await _run(session, ctx, TRADE, **args, apply=True)
    assert saved["asset_id"] == held_id and await _count(session, Asset) == 1

    await _asset(session, test_user, test_workspace.id, ticker="MSFT", currency="USD")
    unclear = await _run(session, ctx, TRADE, **{**args, "price": 420}, apply=True)
    assert len(unclear["existing_holdings"]) == 2 and "ask which holding" in unclear["error"]
    assert await _count(session, AssetTransaction) == 1


# --- Payouts ------------------------------------------------------------------


def _payout(asset, amount=100, **extra):
    return {"asset_id": str(asset.id), "income_type": "dividend", "amount": amount, "date": DAY, **extra}


async def test_a_payout_is_recorded_once(session, ctx, acme):
    args = _payout(acme, tax_withheld=15)
    preview = await _run(session, ctx, INCOME, **args)
    assert preview["payout"]["net"] == 85.0 and "applied" not in preview
    await session.commit()  # nothing of the preview may be left to save
    assert await _count(session, AssetIncome) == 0
    assert (await _run(session, ctx, INCOME, **args, apply=True))["applied"] is True
    again = await _run(session, ctx, INCOME, **args, apply=True)
    assert "may already be in Securo" in again["error"]
    await session.commit()
    assert await _count(session, AssetIncome) == 1


async def test_bad_payouts_are_refused(session, ctx, acme):
    assert "less than the gross" in (await _run(session, ctx, INCOME, **_payout(acme, tax_withheld=100)))["error"]
    assert "recorded in BRL" in (await _run(session, ctx, INCOME, **_payout(acme, currency="usd")))["error"]
    with pytest.raises(ToolInputError):
        await _run(session, ctx, INCOME, **{**_payout(acme), "income_type": "gift"})


async def test_money_that_arrived_is_linked_instead(session, ctx, acme, broker):
    args = _payout(acme, tax_withheld=15)
    credit = await _credit(session, broker, "85")
    refused = await _run(session, ctx, INCOME, **args, apply=True)
    assert [t["id"] for t in refused["matching_transactions"]] == [credit]
    assert "propose_link_asset_income" in refused["error"]

    link = {"transaction_id": credit, "links": [
        {"asset_id": args["asset_id"], "income_type": "dividend", "tax_withheld": 15}]}
    preview = await _run(session, ctx, LINK, **link)
    assert (preview["links"][0]["gross"], preview["links"][0]["net"], preview["left_of_credit"]) == (100.0, 85.0, 0.0)
    await session.commit()
    assert await _count(session, AssetIncome) == 0
    assert (await _run(session, ctx, LINK, **link, apply=True))["applied"] is True

    # The payout is there now, so typing it as well is caught too.
    typed = await _run(session, ctx, INCOME, **args, apply=True)
    assert typed["possible_duplicates"][0]["linked_transaction_id"] == credit
    await session.commit()
    assert await _count(session, AssetIncome) == 1


async def test_a_typed_payout_stops_its_credit_from_counting_twice(session, ctx, acme, broker):
    await _run(session, ctx, INCOME, **_payout(acme), apply=True)
    credit = await _credit(session, broker, "100")
    link = {"transaction_id": credit, "links": [{"asset_id": str(acme.id), "income_type": "dividend"}]}
    refused = await _run(session, ctx, LINK, **link, apply=True)
    assert "both would count" in refused["error"] and len(refused["possible_duplicates"]) == 1
    await session.commit()
    assert await _count(session, AssetIncome) == 1


async def test_one_deposit_pays_for_several_holdings(session, ctx, acme, beta, broker):
    acme_id, beta_id = str(acme.id), str(beta.id)
    credit = await _credit(session, broker, "100")
    both = [{"asset_id": i, "income_type": "dividend"} for i in (acme_id, beta_id)]
    assert "give each link its amount" in (await _run(session, ctx, LINK, transaction_id=credit, links=both))["error"]
    await _run(session, ctx, LINK, transaction_id=credit, links=[{**both[0], "amount": 60}], apply=True)
    # The first link stays, and the second takes what is left.
    saved = await _run(session, ctx, LINK, transaction_id=credit, links=[both[1]], apply=True)
    assert {x["asset_id"]: x["part_of_credit"] for x in saved["links"]} == {acme_id: 60.0, beta_id: 40.0}
    over = await _run(session, ctx, LINK, transaction_id=credit, links=[{**both[1], "amount": 41}])
    assert "more than the transaction" in over["error"]
    gone = await _run(session, ctx, LINK, transaction_id=credit, unlink=[acme_id], apply=True)
    assert [x["asset_id"] for x in gone["links"]] == [beta_id]


async def test_only_a_credit_can_be_a_payout(session, ctx, acme, broker):
    debit = await _credit(session, broker, "50", type="debit")
    link = [{"asset_id": str(acme.id), "income_type": "dividend"}]
    assert "Only a credit" in (await _run(session, ctx, LINK, transaction_id=debit, links=link))["error"]


async def test_the_summary_adds_up_what_was_received(session, ctx, acme, beta, test_user):
    test_user.preferences = {**(test_user.preferences or {}), "currency_display": "BRL"}
    await session.commit()
    for args in (
        _payout(acme, 100, tax_withheld=15),
        _payout(beta, 50, income_type="distribution", date="2026-04-05"),
        _payout(beta, 70, income_type="return_of_capital"),
        _payout(beta, 33, date=(app_today() + timedelta(days=20)).isoformat()),
    ):
        assert (await _run(session, ctx, INCOME, **args, apply=True))["applied"] is True
    summary = await _run(session, ctx, SUMMARY)
    assert (summary["currency"], summary["gross"], summary["tax_withheld"], summary["net"]) == ("BRL", 150.0, 15.0, 135.0)
    assert [(m["month"], m["net"]) for m in summary["months"]] == [("2026-03", 85.0), ("2026-04", 50.0)]
    assert [h["asset_name"] for h in summary["by_holding"]] == ["Acme", "Beta"]
    assert (await _run(session, ctx, SUMMARY, start_date="2026-04-01"))["net"] == 50.0
