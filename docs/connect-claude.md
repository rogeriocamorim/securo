# Use Securo from Claude

Connect Claude Code or Claude Desktop to Securo to ask about your money, add expenses, and save a receipt from a photo. It works from the machine that runs Securo or from another one.

## 1. Turn on the MCP server

In Securo's `.env`:

```bash
AGENTS_ENABLED=true
COMPOSE_PROFILES=agents
```

If `COMPOSE_PROFILES` already has a value, separate them with a comma. Then run `docker compose up -d`. No AI provider is needed in Securo: Claude does the reading.

## 2. Let the other machine reach it

Skip this if Claude runs on the same machine as Securo.

The server listens only on its own machine by default. Pick one way in, and never publish the port as plain `http://` on the internet or on a network you don't trust: the token would travel unencrypted.

**A private network (Tailscale, WireGuard or another VPN).** Find the address of the Securo machine in it (`tailscale ip -4` for Tailscale) and add to `.env`:

```bash
AGENTS_MCP_EXTERNAL_HOST_PORT=100.64.0.10:8765
AGENTS_EXTERNAL_MCP_URL=http://100.64.0.10:8765/mcp
```

Use your own address in both, then run `docker compose up -d`. The VPN encrypts the traffic.

**An SSH tunnel.** Change nothing in Securo. On the machine with Claude, keep this running and use `http://127.0.0.1:8765/mcp` as the address:

```bash
ssh -N -L 8765:127.0.0.1:8765 you@securo-machine
```

**An HTTPS domain.** Send `/mcp` in your reverse proxy to port 8765 and set `AGENTS_EXTERNAL_MCP_URL=https://securo.example.com/mcp`. Anyone can then reach the endpoint, and the token is all that protects it.

## 3. Create a token

In Securo, open **Agents → AI providers → External MCP access** and choose **Generate token**. The token works for the workspace you are in, and is shown once. The panel fills in the snippets below for you.

**Claude Code**

```bash
claude mcp add --transport http securo http://100.64.0.10:8765/mcp --header "Authorization: Bearer YOUR_TOKEN"
```

**Claude Desktop** needs [Node.js](https://nodejs.org) on its machine. Open **Settings → Developer → Edit Config**, add this and restart Claude:

```json
{
  "mcpServers": {
    "securo": {
      "command": "npx",
      "args": [
        "-y",
        "mcp-remote",
        "http://100.64.0.10:8765/mcp",
        "--allow-http",
        "--header",
        "Authorization:${AUTH_HEADER}"
      ],
      "env": { "AUTH_HEADER": "Bearer YOUR_TOKEN" }
    }
  }
}
```

Leave out `--allow-http` with an `https://` address. `mcp-remote` is a third-party package that runs on your computer and passes the calls on. It is needed because Claude's own remote connectors call from Anthropic's servers, which can't reach a private address.

## 4. Try it

- "How much did I spend on restaurants this month?"
- "Add 32.50 for lunch today on my Visa."
- "How much is my Visa bill, and when is it due?"
- "The shoe store refunded me 80. Link it to the purchase."
- "Split last night's dinner with Ana and Bob", then "Ana paid me her part."
- "I bought 10 MSFT at 410 yesterday, record it." Securo only keeps the record: it never places orders.
- "How much did I get in dividends this year?"
- Attach a photo of a receipt: "Save this, I paid with my Visa."

For a receipt, Claude reads the items, matches each to one of your categories or proposes a new one, and shows you the result. After your yes, Securo saves one expense divided across those categories. If the bank already imported the purchase, Claude can divide that entry instead of adding a second one. The photo itself is not stored in Securo.

## Keep it safe

- **The token can read and change everything in its workspace.** Treat it like a password.
- **Leave Claude's approval prompt on for the `propose_*` tools.** Claude is told to show a preview and wait for your yes, but Securo can't check that it did.
- **What Claude reads from Securo goes to Anthropic**, like anything else in your conversations.
- Tokens last 90 days (`AGENTS_MCP_EXTERNAL_TTL_DAYS`). They can't be revoked one by one: setting a new `AGENTS_MCP_JWT_SECRET` and restarting ends all of them. Someone removed from the workspace loses access at once.

## If it doesn't connect

- `http://ADDRESS:8765/health` should answer `{"status":"ok",...}` from the machine with Claude. If not, check step 2.
- **401**: the token expired, or the signing key changed. Create a new one.
- **"read-only"**: your role in that workspace is viewer.
