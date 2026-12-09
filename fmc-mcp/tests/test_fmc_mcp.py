import json
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import server  # noqa: E402
from fmc_client import FmcClient, FmcError, clean_path  # noqa: E402

DOMAIN = "e276abec-e0f2-11e3-8169-6d9ed49b625f"
BASE = "https://api.us.security.cisco.com/firewall"
POLICY = "11111111-2222-3333-4444-555555555555"
DEV = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
FMC_ROOT = f"/firewall/v1/cdfmc/api/fmc_config/v1/domain/{DOMAIN}/"


class Fake:
    def __init__(self, routes):
        self.routes = routes
        self.calls: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        handler = self.routes.get((request.method, request.url.path))
        if handler is None:
            return httpx.Response(404, json={"error": "no route"})
        return handler(request) if callable(handler) else httpx.Response(200, json=handler)


def make_client(routes, **kw):
    fake = Fake(routes)
    client = FmcClient(
        token="secret-token",
        base_url=BASE,
        transport=httpx.MockTransport(fake),
        retry_backoff=0,
        **kw,
    )
    return client, fake


INVENTORY = ("GET", "/firewall/v1/inventory/managers")
INVENTORY_BODY = {"count": 1, "items": [{"uid": "u1", "deviceType": "CDFMC", "fmcDomainUid": DOMAIN}]}


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("FMC_MCP_AUDIT_LOG", str(tmp_path / "audit.jsonl"))
    monkeypatch.delenv("FMC_MCP_ALLOW_WRITE", raising=False)
    yield
    server.set_client(None)


@pytest.mark.parametrize("bad", ["", "../x", "a/../b", "a//b", "http://x", "a?b=1", "a\\b", "a b"])
def test_clean_path_rejects(bad):
    with pytest.raises(FmcError):
        clean_path(bad)


def test_clean_path_ok():
    assert clean_path("/policy/accesspolicies/abc") == "policy/accesspolicies/abc"


def test_from_env_regions_and_validation():
    c = FmcClient.from_env({"SCC_API_TOKEN": "t", "SCC_REGION": "eu"})
    assert c._base == "https://api.eu.security.cisco.com/firewall"
    with pytest.raises(FmcError):
        FmcClient.from_env({"SCC_API_TOKEN": "t", "SCC_REGION": "mars"})
    with pytest.raises(FmcError):
        FmcClient.from_env({"SCC_REGION": "us"})
    with pytest.raises(FmcError):
        FmcClient.from_env({"SCC_API_TOKEN": "t", "FMC_DOMAIN_UUID": "nope"})


async def test_domain_discovery_cached_and_bearer_sent():
    client, fake = make_client(
        {INVENTORY: INVENTORY_BODY, ("GET", FMC_ROOT + "policy/accesspolicies"): {"items": [], "paging": {"count": 0}}}
    )
    await client.fmc("GET", "policy/accesspolicies")
    await client.fmc("GET", "policy/accesspolicies")
    inv = [r for r in fake.calls if r.url.path.endswith("/inventory/managers")]
    assert len(inv) == 1
    assert inv[0].url.params["q"] == "deviceType:CDFMC"
    assert all(r.headers["Authorization"] == "Bearer secret-token" for r in fake.calls)


async def test_no_cdfmc_on_tenant():
    client, _ = make_client({INVENTORY: {"count": 0, "items": []}})
    with pytest.raises(FmcError, match="no cloud-delivered FMC"):
        await client.domain_uuid()


async def test_pinned_domain_skips_inventory():
    client, fake = make_client({("GET", FMC_ROOT + "x"): {"ok": 1}}, domain_uuid=DOMAIN)
    await client.fmc("GET", "x")
    assert len(fake.calls) == 1


async def test_pagination_and_truncation():
    pages = {
        0: {"items": [{"id": i, "links": {"self": "x"}} for i in range(3)], "paging": {"count": 5, "next": ["n"]}},
        3: {"items": [{"id": i} for i in range(3, 5)], "paging": {"count": 5}},
    }

    def handler(req):
        return httpx.Response(200, json=pages[int(req.url.params["offset"])])

    client, fake = make_client({("GET", FMC_ROOT + "object/hosts"): handler}, domain_uuid=DOMAIN)
    res = await client.list_all("object/hosts", max_items=100)
    assert res["count"] == 5 and "truncated" not in res
    assert all("links" not in i for i in res["items"])

    res = await client.list_all("object/hosts", max_items=3)
    assert res["count"] == 3 and res["total"] == 5 and res["truncated"] is True


async def test_retry_on_429_then_success():
    state = {"n": 0}

    def handler(req):
        state["n"] += 1
        if state["n"] < 3:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(200, json={"ok": True})

    client, _ = make_client({("GET", FMC_ROOT + "x"): handler}, domain_uuid=DOMAIN)
    assert await client.fmc("GET", "x") == {"ok": True}
    assert state["n"] == 3


async def test_error_mapping_does_not_leak_token():
    body = {"error": {"category": "FRAMEWORK", "messages": [{"description": "bad thing"}]}}
    client, _ = make_client({("GET", FMC_ROOT + "x"): lambda r: httpx.Response(401, json=body)}, domain_uuid=DOMAIN)
    with pytest.raises(FmcError) as ei:
        await client.fmc("GET", "x")
    assert ei.value.status == 401
    assert ei.value.details["messages"] == ["bad thing"]
    assert "secret-token" not in json.dumps(ei.value.to_dict())


async def test_tool_registration():
    names = {t.name for t in await server.mcp.list_tools()}
    assert {
        "get_cdfmc_info", "list_devices", "list_access_rules", "list_objects", "fmc_get",
        "create_network_object", "delete_network_object", "deploy_changes",
    } <= names


async def call(_tool, **args):
    out = await server.mcp.call_tool(_tool, args)
    content = out[0] if isinstance(out, tuple) else out
    return json.loads(content[0].text)


async def test_get_cdfmc_info_tool():
    client, _ = make_client({INVENTORY: INVENTORY_BODY})
    server.set_client(client)
    res = await call("get_cdfmc_info")
    assert res["provisioned"] is True and res["manager"]["fmcDomainUid"] == DOMAIN


async def test_list_access_rules_validates_uuid():
    client, _ = make_client({}, domain_uuid=DOMAIN)
    server.set_client(client)
    res = await call("list_access_rules", policy_id="not-a-uuid")
    assert res["ok"] is False and "UUID" in res["error"]


async def test_list_objects_uses_name_or_value_filter():
    seen = {}

    def handler(req):
        seen.update(req.url.params)
        return httpx.Response(200, json={"items": [{"name": "h1"}], "paging": {"count": 1}})

    client, _ = make_client({("GET", FMC_ROOT + "object/hosts"): handler}, domain_uuid=DOMAIN)
    server.set_client(client)
    res = await call("list_objects", object_type="host", name_filter="10.1.1.1")
    assert seen["filter"] == "nameOrValue:10.1.1.1" and seen["expanded"] == "true"
    assert res["count"] == 1
    bad = await call("list_objects", object_type="host", name_filter="a;b")
    assert bad["ok"] is False


async def test_fmc_get_rejects_traversal_and_does_not_call_out():
    client, fake = make_client({}, domain_uuid=DOMAIN)
    server.set_client(client)
    res = await call("fmc_get", path="../../etc")
    assert res["ok"] is False and not fake.calls


async def test_writes_disabled_by_default():
    client, fake = make_client({}, domain_uuid=DOMAIN)
    server.set_client(client)
    res = await call("create_network_object", object_type="host", name="h", value="10.0.0.1")
    assert res["ok"] is False and "disabled" in res["error"] and not fake.calls


async def test_create_object_when_enabled(monkeypatch):
    monkeypatch.setenv("FMC_MCP_ALLOW_WRITE", "1")
    sent = {}

    def handler(req):
        sent.update(json.loads(req.content))
        return httpx.Response(201, json={"id": "x", "name": "h", "links": {}})

    client, _ = make_client({("POST", FMC_ROOT + "object/fqdns"): handler}, domain_uuid=DOMAIN)
    server.set_client(client)
    res = await call("create_network_object", object_type="fqdn", name="web", value="example.com")
    assert res["ok"] and sent == {
        "name": "web", "type": "FQDN", "value": "example.com", "dnsResolution": "IPV4_AND_IPV6",
    }
    bad = await call("create_network_object", object_type="host", name="bad;name", value="1.1.1.1")
    assert bad["ok"] is False


async def test_delete_and_deploy_require_confirm(monkeypatch):
    monkeypatch.setenv("FMC_MCP_ALLOW_WRITE", "1")
    client, fake = make_client({}, domain_uuid=DOMAIN)
    server.set_client(client)
    assert (await call("delete_network_object", object_type="host", object_id=DEV))["ok"] is False
    assert (await call("deploy_changes", device_ids=[DEV]))["ok"] is False
    assert not fake.calls


async def test_deploy_uses_pending_version(monkeypatch):
    monkeypatch.setenv("FMC_MCP_ALLOW_WRITE", "1")
    sent = {}

    def deploy(req):
        sent.update(json.loads(req.content))
        return httpx.Response(202, json={"type": "DeploymentRequest", "id": "job"})

    routes = {
        ("GET", FMC_ROOT + "deployment/deployabledevices"): {
            "items": [{"version": "1700000000", "device": {"id": DEV}}],
            "paging": {"count": 1},
        },
        ("POST", FMC_ROOT + "deployment/deploymentrequests"): deploy,
    }
    client, _ = make_client(routes, domain_uuid=DOMAIN)
    server.set_client(client)
    res = await call("deploy_changes", device_ids=[DEV], confirm=True)
    assert res["ok"] and sent["version"] == "1700000000" and sent["deviceList"] == [DEV]
    other = "00000000-0000-0000-0000-000000000000"
    miss = await call("deploy_changes", device_ids=[other], confirm=True)
    assert miss["ok"] is False and "no pending changes" in miss["error"]


async def test_audit_log_written(tmp_path):
    client, _ = make_client({INVENTORY: INVENTORY_BODY})
    server.set_client(client)
    await call("get_cdfmc_info")
    lines = (tmp_path / "audit.jsonl").read_text().splitlines()
    assert json.loads(lines[-1])["tool"] == "get_cdfmc_info"
    assert "secret-token" not in "".join(lines)


async def test_bearer_middleware():
    seen = []

    async def app(scope, receive, send):
        seen.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    mw = server.BearerAuthMiddleware(app, ["good"])

    async def hit(header):
        out = []

        async def send(m):
            out.append(m)

        scope = {"type": "http", "path": "/mcp", "headers": [(b"authorization", header)] if header else []}
        await mw(scope, None, send)
        return out[0]["status"]

    assert await hit(b"Bearer good") == 200
    assert await hit(b"Bearer bad") == 401
    assert await hit(b"") == 401
    assert await hit(b"Basic good") == 401


def test_http_refuses_without_tokens(monkeypatch):
    for k in list(__import__("os").environ):
        if k.startswith("MCP_TOKEN__"):
            monkeypatch.delenv(k)
    with pytest.raises(SystemExit):
        server.build_http_app("streamable-http")
    monkeypatch.setenv("MCP_TOKEN__t", "x")
    assert server.build_http_app("streamable-http") is not None
