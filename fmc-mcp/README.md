# fmc-mcp: Cisco Security Cloud Control cloud-delivered FMC (cdFMC)

A standalone MCP server (Python, FastMCP) that lets an agent inspect and, optionally,
change the **cloud-delivered Firewall Management Center** in a Cisco **Security Cloud
Control** tenant. It follows the same conventions as [`ssh-ops-mcp`](../ssh-ops-mcp/README.md):
env-file config, Bearer-protected `streamable-http`, an audit log, and writes off by default.

> Reference lab code, not a supported Cisco product.

## How it talks to cdFMC

```
Agent -> fmc-mcp -> https://api.<region>.security.cisco.com/firewall/v1/cdfmc/api/fmc_config/v1/domain/<uuid>/...
                    Authorization: Bearer <SCC API token>
```

The domain UUID comes from `GET /v1/inventory/managers?q=deviceType:CDFMC`
(`items[0].fmcDomainUid`) and is cached. Pin it with `FMC_DOMAIN_UUID` if you use a
non-default FMC domain.

Create the token in Security Cloud Control under **Settings > User Management > Generate
API Token**, ideally for a dedicated API-only user. Read tools need at least read-only
rights; write tools need Edit-only or higher.

## Tools

| Tool | Type | Purpose |
|------|------|---------|
| `get_cdfmc_info` | read | cdFMC inventory record: version, connectivity, config state, domain UUID |
| `get_server_version` | read | FMC platform version/build |
| `list_devices`, `get_device` | read | Managed firewalls (model, version, health, policy) |
| `list_access_policies`, `get_access_policy`, `list_access_rules` | read | Access control policies and ordered rules |
| `list_objects`, `get_object` | read | host, network, fqdn, range, networkgroup, networkaddress, url, urlgroup, port, portgroup, securityzone |
| `list_deployable_devices`, `list_deployment_history` | read | Staged changes and deployment jobs |
| `get_task_status` | read | Poll an asynchronous FMC task |
| `get_health_alerts` | read | Active health alerts |
| `list_audit_records` | read | Who changed what, optionally by `username` / `subsystem` |
| `fmc_get` | read | GET any other path under the domain (validated relative path, auto-paged) |
| `create_network_object` | write | Create host / network / fqdn / range (staged) |
| `delete_network_object` | write | Delete by UUID, needs `confirm=true` |
| `deploy_changes` | write | Deploy staged changes to devices, needs `confirm=true` |

List tools return at most `max_items` (default 100, cap 1000) and flag `truncated`.
FMC `links` blocks are stripped to keep results small. Errors come back as
`{"ok": false, "error": ..., "status": ...}`.

## Safety model

- **Writes are off.** Set `FMC_MCP_ALLOW_WRITE=1` on the MCP host to enable them. Otherwise
  write tools refuse without contacting SCC.
- `delete_network_object` and `deploy_changes` also require `confirm=true` per call.
- `deploy_changes` only accepts devices that currently have pending changes and uses the
  version FMC reports for them.
- Inputs are validated: UUIDs for IDs, a conservative charset for names and filters, and
  `fmc_get` rejects absolute URLs, `..`, query strings and odd characters in paths.
- HTTP transports require `Authorization: Bearer <MCP_TOKEN__*>` (constant-time compare)
  and refuse to start without a token unless `FMC_MCP_AUTH=0`. The default bind is `127.0.0.1`.
- The SCC token never appears in results, errors or the audit log
  (`data/audit.jsonl`, one JSON line per call).
- 429/502/503/504 are retried up to 3 times, honouring `Retry-After`.

## Run

```bash
cd fmc-mcp
pip install -r requirements.txt
cp ../config-templates/fmc-mcp.env.example .env   # edit, then:
set -a; . ./.env; set +a
python server.py                                  # stdio
FMC_MCP_TRANSPORT=streamable-http python server.py   # http://127.0.0.1:8768/mcp
```

Note: `mcp` 2.x renamed `FastMCP`; this module pins `mcp<2`, matching `ssh-ops-mcp`'s API usage.

Client config (stdio):

```json
{
  "mcpServers": {
    "fmc": {
      "command": "python",
      "args": ["/path/to/clawlab/fmc-mcp/server.py"],
      "env": { "SCC_API_TOKEN": "...", "SCC_REGION": "us" }
    }
  }
}
```

Container:

```bash
podman build -t fmc-mcp fmc-mcp
podman run --rm -p 127.0.0.1:8768:8768 --env-file .env -v fmc-mcp-data:/data fmc-mcp
```

## Configuration

| Variable | Default | Meaning |
|----------|---------|---------|
| `SCC_API_TOKEN` | required | Security Cloud Control API token |
| `SCC_REGION` | `us` | `us`, `eu`, `apj`, `au`, `in`, `uae`, `fedramp`, `il5` |
| `SCC_BASE_URL` | from region | Override the API base URL |
| `FMC_DOMAIN_UUID` | discovered | Pin the FMC domain |
| `FMC_MCP_ALLOW_WRITE` | `0` | Enable create/delete/deploy |
| `FMC_MCP_TRANSPORT` | `stdio` | `stdio`, `streamable-http`, `sse` |
| `FMC_MCP_HOST` / `FMC_MCP_PORT` | `127.0.0.1` / `8768` | HTTP bind |
| `MCP_TOKEN__<name>` | none | Accepted Bearer tokens for HTTP |
| `FMC_MCP_AUTH` | `1` | `0` disables HTTP auth (not recommended) |
| `FMC_MCP_TLS_CERT` / `FMC_MCP_TLS_KEY` | none | Serve HTTPS |
| `FMC_MCP_AUDIT_LOG` | `data/audit.jsonl` | Audit log path |
| `FMC_MCP_TIMEOUT` | `60` | Upstream timeout, seconds |

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest
```

Tests use `httpx.MockTransport`; no SCC tenant is needed. Live validation against a real
tenant has not been done yet; start with the read tools and `SCC_REGION`.

## Roadmap

- Access rule create/update/reorder and policy assignment, behind the existing write gate
- Four-eyes approval through the ssh-ops change queue for `deploy_changes`
- Intrusion, file, SSL and NAT policy read tools; VPN topologies
- Fold into the portal / claw-auth PAT flow (`skops_` tokens) instead of static `MCP_TOKEN__*`
