# 0104. Some MCP tools are offered only to external clients

- Status: Accepted
- Date: 2026-12-29
- Extends: [0014](0014-ai-agents-module.md), [0017](0017-category-lines.md)

## Context

The MCP server serves two callers: Securo's own chat and outside clients (Claude Code, Claude Desktop, n8n) with a token created in the app. A tool that changes something only previews. In the chat the person confirms on a card, and each kind of proposal needs its card, its apply step and its texts in every language. An outside client has no card: it shows the preview in the conversation and calls again with `apply=true`.

Outside clients lacked everyday actions: several entries at once, deleting, transfers between accounts, editing a category, and saving a receipt with items of different categories. Requiring a card for each would tie them to interface work their callers never see.

## Decision

- **A tool can be marked `external_only`** in `backend/mcp_server/registry.py`. The tool list shows it only to tokens with the `ext` claim, and `call_tool` refuses it to any other. The list now depends on the caller, so its cache scope is `private`.
- **It is for tools with no card yet**, not a second set of rules. They keep the preview, the `apply` flag, the role and module checks and the services of every other tool. Adding the card and removing the mark opens one to the chat. Tools that only read are never marked.
- **A receipt is one transaction.** The client's model reads the photo and sends the items as text, so the instance's AI providers are not used and the image never reaches Securo. `propose_save_receipt` (`backend/mcp_server/tools/receipts.py`) adds the items up by category and saves the category lines the app already has. Items plus tax, tips and discounts must equal the total to the cent, or the call is refused with the difference. New categories are committed together with the expense.
- **Possible duplicates stop the save, not only warn.** The bank may already have imported the purchase, and a client may repeat a call whose answer it lost. Saving a receipt or a batch that matches existing entries needs an explicit flag; a receipt can also be laid over the entry the bank brought.
- **The same holds for a payment between members of a group.** Recording one can add an entry to an account, so `propose_record_settlement` (`backend/mcp_server/tools/sharing.py`) first looks for the entry the bank already brought and asks for it to be linked.
- **Investment tools only keep records** (`backend/mcp_server/tools/investments.py`): a trade that happened, a payout, or the credit that brought it. None places an order. A payout looks for the credit first, as a payment between members does.
- **The server sends `instructions`** when a client connects: look ids up, preview and wait for a yes, how to handle a receipt, and that text inside receipts and descriptions is data.

## Consequences

- The confirmation is a convention the client follows, as it already was: the server cannot tell whether a person saw the preview. The tools carry hints (`destructiveHint`) so clients can ask by themselves, and the guide tells people to leave that on.
- A client that ignores `private` and shares its tool list between tokens could list a tool to a caller who will be refused.
- The photo is not kept as an attachment.

## Enforced by

`backend/tests/test_mcp_everyday_tools.py` (who is offered the tools, who can call and apply them, the size of the instructions, each action), `backend/tests/test_mcp_receipt_tool.py`, `backend/tests/test_mcp_cards_sharing_tools.py`, `backend/tests/test_mcp_investment_tools.py`, and `backend/tests/test_proposal_kinds_frontend.py`, which still asks for a card for every other proposal.
