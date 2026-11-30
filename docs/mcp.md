# Connecting an MCP client

`mcp_servers/shopping.py` and `mcp_servers/merchant.py` expose the same 13- and 19-tool
role surface the Messages API host uses — `search_products`,
cart and order tools, `search_policies`, and `get_fulfillment_options` on the shopping
side; business metrics, listings, the staged-change queue, and `apply_change` on the
merchant side — through the same executor and gates as those paths. They are not the
StateSet iCommerce engine's own MCP server, which exposes 900+ raw engine operations
behind a `--apply` flag. Connect an MCP client (Claude Code, Claude Desktop, Cursor) to
these two servers to drive the identical store through the identical role surface.

## Connecting

Both servers run over `streamable-http` and read identity from the environment — never
from a tool argument or from the client.

```json
{
  "mcpServers": {
    "acme-storefront": {
      "command": "/path/to/stateset-icommerce-agents/.venv/bin/python",
      "args": ["-m", "mcp_servers.shopping"],
      "env": {
        "ACME_CUSTOMER": "rowan@example.invalid",
        "STOREFRONT_MCP_DB": "/path/to/stateset-icommerce-agents/acme.db"
      }
    },
    "acme-merchant-back-office": {
      "command": "/path/to/stateset-icommerce-agents/.venv/bin/python",
      "args": ["-m", "mcp_servers.merchant"],
      "env": {
        "ACME_OPERATOR": "user:acme-operator",
        "MERCHANT_MCP_DB": "/path/to/stateset-icommerce-agents/acme.db"
      }
    }
  }
}
```

For a client that speaks HTTP directly rather than spawning the process itself, run
`python -m mcp_servers.shopping` / `python -m mcp_servers.merchant` and point the client
at `http://127.0.0.1:8300/mcp` / `http://127.0.0.1:8301/mcp` (ports configurable via
`STOREFRONT_MCP_PORT` / `MERCHANT_MCP_PORT`). Both refuse to bind off loopback unless
`STOREFRONT_MCP_UNSAFE_ALLOW_NO_AUTH=1` / `MERCHANT_MCP_UNSAFE_ALLOW_NO_AUTH=1` is set —
this reference server has no authentication of its own, so that variable exists to be
set only once an authenticating gateway is actually in front of it.

## Applying a merchant change requires out-of-band approval

`stage_*` tools only record a proposed change for preview. `apply_change` refuses any
`change_id` that does not have a persisted `ApprovalRecord` in SQLite (with operator id,
timestamp, and a SHA-256 digest of the staged items and, for a promotion or campaign,
the draft stored beside them).

By default, **`host_approve` is not exposed as an MCP tool**, so a connected model cannot
self-approve its own staged changes. Instead, an operator approves out-of-band through
either:

- The FastAPI merchant portal (`POST /merchant/changes/{change_id}/approve`), or
- The local CLI against the same SQLite store:

```bash
python scripts/approve.py --db /path/to/acme.db --list
python scripts/approve.py --db /path/to/acme.db chg-0123456789ab
```

Because approvals are persisted in SQLite (`change_approval` custom objects), an approval
recorded by the portal or CLI is immediately visible to the running MCP server, and
`EngineMerchant.apply_change` verifies both the approval record and its `items_sha256`
digest before mutating live state. Because the host and the MCP server are separate
processes on one store file, the apply itself runs under a file lock (`<db>.lock`), so
the same approved change cannot be applied from both at once.

## Optional opt-in: in-band `host_approve` tool (weaker)

If a local workflow explicitly needs an in-band MCP approval tool, set
`MERCHANT_MCP_UNSAFE_ALLOW_TOOL_APPROVE=1` (or pass `allow_tool_approve=True` to
`build_merchant_server`). **This is weaker than out-of-band approval:** `host_approve` is
an ordinary tool that a model can call on its own initiative (observed in live testing
with `claude-sonnet-4-5`) or that an auto-approving MCP client can execute unattended.
Leave it off (the default) whenever human approval must be enforced by code rather than
model restraint.
