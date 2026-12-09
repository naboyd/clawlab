#!/usr/bin/env python3
"""
fmc-mcp: MCP server for the cloud-delivered Firewall Management Center (cdFMC)
in Cisco Security Cloud Control.

Safety model:
  * Read tools are always available. Mutating tools (create/delete objects, deploy)
    are only registered as usable when FMC_MCP_ALLOW_WRITE=1; otherwise they return
    a refusal without contacting Security Cloud Control.
  * Destructive tools (delete, deploy) additionally require ``confirm=true``.
  * The SCC API token stays on this host; the MCP client only sees tool results.
  * The streamable-http / sse transports require a Bearer token (MCP_TOKEN__* env)
    and refuse to start without one unless FMC_MCP_AUTH=0.
  * Every tool call is appended to a JSONL audit log (no token material).

Run:
    pip install -r requirements.txt
    export SCC_API_TOKEN=... SCC_REGION=us
    python server.py                       # stdio
    FMC_MCP_TRANSPORT=streamable-http python server.py
"""

from __future__ import annotations

import functools
import hmac
import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal

from mcp.server.fastmcp import FastMCP

from fmc_client import FmcClient, FmcError, clean_path, is_uuid, strip_links

log = logging.getLogger("fmc_mcp")

DEFAULT_MAX_ITEMS = 100
HARD_MAX_ITEMS = 1000

# object_type -> (FMC collection path, FMC "type" for create)
OBJECT_TYPES: dict[str, tuple[str, str | None]] = {
    "host": ("object/hosts", "Host"),
    "network": ("object/networks", "Network"),
    "fqdn": ("object/fqdns", "FQDN"),
    "range": ("object/ranges", "Range"),
    "networkgroup": ("object/networkgroups", None),
    "networkaddress": ("object/networkaddresses", None),
    "url": ("object/urls", None),
    "urlgroup": ("object/urlgroups", None),
    "port": ("object/protocolportobjects", None),
    "portgroup": ("object/portobjectgroups", None),
    "securityzone": ("object/securityzones", None),
}
CREATABLE = {"host", "network", "fqdn", "range"}
NAME_OR_VALUE_FILTER = {"host", "network", "fqdn", "range", "networkgroup", "networkaddress"}
_NAME_RE = re.compile(r"^[A-Za-z0-9_.\- ]{1,128}$")
_FILTER_VALUE_RE = re.compile(r"^[A-Za-z0-9_.\-:/ ]{1,128}$")

ObjectType = Literal[
    "host", "network", "fqdn", "range", "networkgroup", "networkaddress",
    "url", "urlgroup", "port", "portgroup", "securityzone",
]
CreatableType = Literal["host", "network", "fqdn", "range"]

mcp = FastMCP(
    "fmc",
    instructions=(
        "Tools for the cloud-delivered Firewall Management Center (cdFMC) in Cisco "
        "Security Cloud Control. Start with get_cdfmc_info. List tools return at most "
        "max_items entries (default 100) and set truncated=true when more exist. "
        "Changes made in cdFMC are staged until deploy_changes pushes them to devices."
    ),
    host=os.environ.get("FMC_MCP_HOST", "127.0.0.1"),
    port=int(os.environ.get("FMC_MCP_PORT", "8768")),
)

_client: FmcClient | None = None


def set_client(client: FmcClient | None) -> None:
    global _client
    _client = client


def get_client() -> FmcClient:
    global _client
    if _client is None:
        _client = FmcClient.from_env()
    return _client


def _truthy(name: str, default: str = "0") -> bool:
    return os.environ.get(name, default).strip().lower() in ("1", "true", "yes", "on")


def writes_enabled() -> bool:
    return _truthy("FMC_MCP_ALLOW_WRITE")


def _audit(tool: str, args: dict[str, Any], outcome: str, detail: str | None = None) -> None:
    path = Path(os.environ.get("FMC_MCP_AUDIT_LOG", "data/audit.jsonl")).expanduser()
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "tool": tool,
        "args": args,
        "outcome": outcome,
    }
    if detail:
        record["detail"] = detail[:300]
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, default=str) + "\n")
    except OSError as exc:
        log.warning("audit log write failed: %s", exc)


def tool(*, write: bool = False):
    """Register an MCP tool with audit logging, error mapping and the write gate."""

    def deco(fn: Callable[..., Awaitable[Any]]):
        @functools.wraps(fn)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            logged = {k: v for k, v in kwargs.items() if k != "confirm"}
            if write and not writes_enabled():
                _audit(fn.__name__, logged, "refused", "writes disabled")
                return {
                    "ok": False,
                    "error": "write operations are disabled; set FMC_MCP_ALLOW_WRITE=1 on the MCP host",
                }
            try:
                result = await fn(*args, **kwargs)
            except FmcError as exc:
                _audit(fn.__name__, logged, "error", f"{exc.status} {exc.message}")
                return exc.to_dict()
            _audit(fn.__name__, logged, "ok")
            return result

        return mcp.tool()(wrapper)

    return deco


def _limit(max_items: int) -> int:
    return max(1, min(int(max_items), HARD_MAX_ITEMS))


def _require_uuid(value: str, what: str) -> str:
    if not is_uuid(value):
        raise FmcError(f"{what} must be a UUID")
    return value


def _quote_filter(value: str) -> str:
    if not _FILTER_VALUE_RE.match(value):
        raise FmcError("name_filter may only contain letters, digits and _ . - : / space")
    return value


# --------------------------------------------------------------------------- #
# Read tools
# --------------------------------------------------------------------------- #


@tool()
async def get_cdfmc_info() -> dict[str, Any]:
    """Inventory record for this tenant's cdFMC: uid, version, connectivity, config state, domain UUID."""
    data = await get_client().inventory_managers()
    items = (data or {}).get("items") or []
    if not items:
        return {"ok": True, "provisioned": False, "message": "no cdFMC on this tenant"}
    return {"ok": True, "provisioned": True, "manager": strip_links(items[0])}


@tool()
async def get_server_version() -> dict[str, Any]:
    """FMC server version and build from the FMC platform API."""
    return {"ok": True, "result": strip_links(await get_client().platform_get("info/serverversion"))}


@tool()
async def list_devices(max_items: int = DEFAULT_MAX_ITEMS, name_filter: str | None = None) -> dict[str, Any]:
    """Firewalls managed by cdFMC (device records: name, model, version, health, access policy)."""
    extra = {"filter": f"name:{_quote_filter(name_filter)}"} if name_filter else None
    res = await get_client().list_all(
        "devices/devicerecords", max_items=_limit(max_items), expanded=True, extra=extra
    )
    return {"ok": True, **res}


@tool()
async def get_device(device_id: str) -> dict[str, Any]:
    """One managed device record by UUID."""
    _require_uuid(device_id, "device_id")
    body = await get_client().fmc("GET", f"devices/devicerecords/{device_id}")
    return {"ok": True, "device": strip_links(body)}


@tool()
async def list_access_policies(max_items: int = DEFAULT_MAX_ITEMS) -> dict[str, Any]:
    """Access control policies."""
    res = await get_client().list_all("policy/accesspolicies", max_items=_limit(max_items), expanded=True)
    return {"ok": True, **res}


@tool()
async def get_access_policy(policy_id: str) -> dict[str, Any]:
    """One access control policy by UUID (default action, description, metadata)."""
    _require_uuid(policy_id, "policy_id")
    body = await get_client().fmc("GET", f"policy/accesspolicies/{policy_id}")
    return {"ok": True, "policy": strip_links(body)}


@tool()
async def list_access_rules(policy_id: str, max_items: int = DEFAULT_MAX_ITEMS) -> dict[str, Any]:
    """Rules in an access control policy, in rule order, with source/destination, ports, action and logging."""
    _require_uuid(policy_id, "policy_id")
    res = await get_client().list_all(
        f"policy/accesspolicies/{policy_id}/accessrules", max_items=_limit(max_items), expanded=True
    )
    return {"ok": True, **res}


@tool()
async def list_objects(
    object_type: ObjectType, name_filter: str | None = None, max_items: int = DEFAULT_MAX_ITEMS
) -> dict[str, Any]:
    """List network/URL/port/zone objects. name_filter matches name or value for network-type objects."""
    path, _ = OBJECT_TYPES[object_type]
    extra = None
    client_side: str | None = None
    if name_filter:
        _quote_filter(name_filter)
        if object_type in NAME_OR_VALUE_FILTER:
            extra = {"filter": f"nameOrValue:{name_filter}"}
        else:
            client_side = name_filter.lower()
    res = await get_client().list_all(path, max_items=_limit(max_items), expanded=True, extra=extra)
    if client_side:
        res["items"] = [i for i in res["items"] if client_side in str(i.get("name", "")).lower()]
        res["count"] = len(res["items"])
    return {"ok": True, **res}


@tool()
async def get_object(object_type: ObjectType, object_id: str) -> dict[str, Any]:
    """One object by type and UUID."""
    _require_uuid(object_id, "object_id")
    path, _ = OBJECT_TYPES[object_type]
    body = await get_client().fmc("GET", f"{path}/{object_id}")
    return {"ok": True, "object": strip_links(body)}


@tool()
async def list_deployable_devices(max_items: int = DEFAULT_MAX_ITEMS) -> dict[str, Any]:
    """Devices with staged changes that have not been deployed yet."""
    res = await get_client().list_all("deployment/deployabledevices", max_items=_limit(max_items), expanded=True)
    return {"ok": True, **res}


@tool()
async def list_deployment_history(max_items: int = 25) -> dict[str, Any]:
    """Recent deployment jobs and their status."""
    res = await get_client().list_all("deployment/jobhistories", max_items=_limit(max_items), expanded=True)
    return {"ok": True, **res}


@tool()
async def get_task_status(task_id: str) -> dict[str, Any]:
    """Status of an asynchronous FMC task (for example the task returned by deploy_changes)."""
    _require_uuid(task_id, "task_id")
    body = await get_client().fmc("GET", f"job/taskstatuses/{task_id}")
    return {"ok": True, "task": strip_links(body)}


@tool()
async def get_health_alerts(max_items: int = DEFAULT_MAX_ITEMS) -> dict[str, Any]:
    """Active health alerts across managed devices."""
    res = await get_client().list_all("health/alerts", max_items=_limit(max_items), expanded=True)
    return {"ok": True, **res}


@tool()
async def list_audit_records(
    max_items: int = 50, username: str | None = None, subsystem: str | None = None
) -> dict[str, Any]:
    """FMC audit log: who changed what and when. Optionally filter by username or subsystem."""
    extra: dict[str, Any] = {}
    if username:
        extra["username"] = _quote_filter(username)
    if subsystem:
        extra["subsystem"] = _quote_filter(subsystem)
    res = await get_client().list_all(
        "audit/auditrecords", max_items=_limit(max_items), expanded=True, extra=extra or None
    )
    return {"ok": True, **res}


@tool()
async def fmc_get(path: str, params: dict[str, Any] | None = None, max_items: int = DEFAULT_MAX_ITEMS) -> dict[str, Any]:
    """Read-only escape hatch: GET any FMC config path under the domain, e.g. 'policy/intrusionpolicies'.

    List endpoints are paged automatically. Use for endpoints without a dedicated tool.
    """
    clean_path(path)
    safe = {k: v for k, v in (params or {}).items() if k not in ("offset", "limit") and isinstance(v, (str, int, bool))}
    body = await get_client().fmc("GET", path, params=safe)
    if isinstance(body, dict) and "items" in body and "paging" in body:
        if (body["paging"] or {}).get("next"):
            res = await get_client().list_all(path, max_items=_limit(max_items), extra=safe)
            return {"ok": True, **res}
        items = strip_links(body["items"])[: _limit(max_items)]
        return {"ok": True, "count": len(items), "items": items}
    return {"ok": True, "result": strip_links(body)}


# --------------------------------------------------------------------------- #
# Write tools (FMC_MCP_ALLOW_WRITE=1)
# --------------------------------------------------------------------------- #


@tool(write=True)
async def create_network_object(
    object_type: CreatableType, name: str, value: str, description: str = ""
) -> dict[str, Any]:
    """Create a host (IP), network (CIDR), fqdn, or range (a-b) object. Staged until deploy_changes."""
    if not _NAME_RE.match(name):
        raise FmcError("name must be 1-128 chars of letters, digits, space, _ . -")
    if not value or len(value) > 256 or any(c in value for c in "\r\n"):
        raise FmcError("value is empty or invalid")
    path, fmc_type = OBJECT_TYPES[object_type]
    payload: dict[str, Any] = {"name": name, "type": fmc_type, "value": value.strip()}
    if description:
        payload["description"] = description[:1024]
    if object_type == "fqdn":
        payload["dnsResolution"] = "IPV4_AND_IPV6"
    body = await get_client().fmc("POST", path, json=payload)
    return {"ok": True, "created": strip_links(body), "next": "call deploy_changes to push to devices"}


@tool(write=True)
async def delete_network_object(object_type: CreatableType, object_id: str, confirm: bool = False) -> dict[str, Any]:
    """Delete a host, network, fqdn or range object by UUID. Requires confirm=true. FMC refuses if it is in use."""
    _require_uuid(object_id, "object_id")
    if not confirm:
        return {"ok": False, "error": "refusing to delete without confirm=true"}
    path, _ = OBJECT_TYPES[object_type]
    body = await get_client().fmc("DELETE", f"{path}/{object_id}")
    return {"ok": True, "deleted": strip_links(body) or object_id}


@tool(write=True)
async def deploy_changes(device_ids: list[str], confirm: bool = False, ignore_warning: bool = True) -> dict[str, Any]:
    """Deploy staged cdFMC changes to the given devices (UUIDs from list_deployable_devices). Requires confirm=true."""
    if not device_ids:
        raise FmcError("device_ids must not be empty")
    for d in device_ids:
        _require_uuid(d, "device_ids entry")
    if not confirm:
        return {"ok": False, "error": "refusing to deploy without confirm=true"}
    deployable = await get_client().list_all("deployment/deployabledevices", max_items=HARD_MAX_ITEMS)
    versions = {}
    for item in deployable["items"]:
        dev = item.get("device") or {}
        if dev.get("id") in device_ids:
            versions[dev["id"]] = item.get("version")
    missing = [d for d in device_ids if d not in versions]
    if missing:
        raise FmcError(f"no pending changes for devices: {missing}")
    version = max(str(v) for v in versions.values() if v is not None)
    payload = {
        "type": "DeploymentRequest",
        "version": version,
        "forceDeploy": False,
        "ignoreWarning": ignore_warning,
        "deviceList": list(device_ids),
    }
    body = await get_client().fmc("POST", "deployment/deploymentrequests", json=payload)
    return {"ok": True, "deployment": strip_links(body), "next": "poll get_task_status / list_deployment_history"}


# --------------------------------------------------------------------------- #
# HTTP transport auth
# --------------------------------------------------------------------------- #


def configured_tokens(env: dict[str, str] | None = None) -> list[str]:
    e = env if env is not None else os.environ
    return [v for k, v in e.items() if k.startswith("MCP_TOKEN__") and v.strip()]


class BearerAuthMiddleware:
    """Pure-ASGI bearer check so streaming (SSE) responses are not buffered."""

    def __init__(self, app, tokens: list[str]):
        self.app = app
        self.tokens = [t.encode() for t in tokens]

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.lower(): v for k, v in scope.get("headers", [])}
        auth = headers.get(b"authorization", b"")
        presented = auth[7:].strip() if auth[:7].lower() == b"bearer " else b""
        ok = bool(presented) and any(hmac.compare_digest(presented, t) for t in self.tokens)
        if ok:
            await self.app(scope, receive, send)
            return
        body = b'{"error":"unauthorized"}'
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"www-authenticate", b"Bearer"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


def build_http_app(transport: str):
    app = mcp.sse_app() if transport == "sse" else mcp.streamable_http_app()
    if _truthy("FMC_MCP_AUTH", "1"):
        tokens = configured_tokens()
        if not tokens:
            raise SystemExit(
                "refusing to serve HTTP without auth: set MCP_TOKEN__<name>=<secret> or FMC_MCP_AUTH=0"
            )
        app = BearerAuthMiddleware(app, tokens)
    return app


def main() -> None:
    logging.basicConfig(level=os.environ.get("FMC_MCP_LOG_LEVEL", "INFO"))
    transport = os.environ.get("FMC_MCP_TRANSPORT", "stdio").strip().lower()
    if transport == "stdio":
        mcp.run()
        return
    if transport not in ("streamable-http", "sse"):
        raise SystemExit("FMC_MCP_TRANSPORT must be stdio, streamable-http or sse")
    import uvicorn

    kw: dict[str, Any] = {"host": mcp.settings.host, "port": mcp.settings.port}
    cert, key = os.environ.get("FMC_MCP_TLS_CERT"), os.environ.get("FMC_MCP_TLS_KEY")
    if cert and key:
        kw.update(ssl_certfile=cert, ssl_keyfile=key)
    uvicorn.run(build_http_app(transport), **kw)


if __name__ == "__main__":
    main()
