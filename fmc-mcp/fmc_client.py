"""Async client for the cloud-delivered FMC (cdFMC) API in Cisco Security Cloud Control.

All cdFMC calls go through the Security Cloud Control proxy:

    {base}/v1/cdfmc/api/fmc_config/v1/domain/{domain_uuid}/<fmc path>

authenticated with a Security Cloud Control API token (Bearer). The domain UUID is
discovered from ``/v1/inventory/managers?q=deviceType:CDFMC`` unless pinned with
``FMC_DOMAIN_UUID``.
"""

from __future__ import annotations

import asyncio
import os
import re
from typing import Any

import httpx

REGION_BASE_URLS: dict[str, str] = {
    "us": "https://api.us.security.cisco.com/firewall",
    "eu": "https://api.eu.security.cisco.com/firewall",
    "apj": "https://api.apj.security.cisco.com/firewall",
    "au": "https://api.au.security.cisco.com/firewall",
    "in": "https://api.in.security.cisco.com/firewall",
    "uae": "https://api.uae.security.cisco.com/firewall",
    "fedramp": "https://manage.secure.cisco/api/rest",
    "il5": "https://manage.securitydod.cisco/api/rest",
}

RETRYABLE_STATUS = {429, 502, 503, 504}
MAX_RETRIES = 3
FMC_MAX_PAGE = 1000
_SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9_.\-:]+$")
_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


class FmcError(Exception):
    """Raised for configuration problems and non-2xx responses from SCC / cdFMC."""

    def __init__(self, message: str, status: int | None = None, details: Any = None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": False, "error": self.message}
        if self.status is not None:
            out["status"] = self.status
        if self.details is not None:
            out["details"] = self.details
        return out


def is_uuid(value: str) -> bool:
    return bool(_UUID.match(value or ""))


def clean_path(path: str) -> str:
    """Validate a path relative to the FMC domain and return it without leading slash."""
    p = (path or "").strip().lstrip("/")
    if not p:
        raise FmcError("path must not be empty")
    if "?" in p or "#" in p or "\\" in p or "://" in p:
        raise FmcError("path must be a relative FMC path; pass query values via params")
    segments = p.split("/")
    for seg in segments:
        if seg in ("", ".", "..") or not _SAFE_SEGMENT.match(seg):
            raise FmcError(f"invalid path segment: {seg!r}")
    return p


def strip_links(value: Any) -> Any:
    """Drop FMC hypermedia ``links`` blocks, which bloat results without helping an agent."""
    if isinstance(value, dict):
        return {k: strip_links(v) for k, v in value.items() if k != "links"}
    if isinstance(value, list):
        return [strip_links(v) for v in value]
    return value


class FmcClient:
    def __init__(
        self,
        token: str,
        base_url: str,
        domain_uuid: str | None = None,
        timeout: float = 60.0,
        transport: httpx.AsyncBaseTransport | None = None,
        retry_backoff: float = 1.0,
    ) -> None:
        if not token:
            raise FmcError("SCC_API_TOKEN is not set")
        self._base = base_url.rstrip("/")
        self._domain = domain_uuid or None
        self._retry_backoff = retry_backoff
        self._http = httpx.AsyncClient(
            timeout=timeout,
            transport=transport,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "User-Agent": "clawlab-fmc-mcp/0.1",
            },
        )
        self._domain_lock = asyncio.Lock()

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "FmcClient":
        e = env if env is not None else os.environ
        base = e.get("SCC_BASE_URL", "").strip()
        if not base:
            region = e.get("SCC_REGION", "us").strip().lower()
            if region not in REGION_BASE_URLS:
                raise FmcError(
                    f"unknown SCC_REGION {region!r}; expected one of {sorted(REGION_BASE_URLS)}"
                )
            base = REGION_BASE_URLS[region]
        domain = e.get("FMC_DOMAIN_UUID", "").strip() or None
        if domain and not is_uuid(domain):
            raise FmcError("FMC_DOMAIN_UUID is not a valid UUID")
        return cls(
            token=e.get("SCC_API_TOKEN", "").strip(),
            base_url=base,
            domain_uuid=domain,
            timeout=float(e.get("FMC_MCP_TIMEOUT", "60")),
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _request(
        self,
        method: str,
        url: str,
        params: dict[str, Any] | None = None,
        json: Any = None,
    ) -> Any:
        clean_params = {k: v for k, v in (params or {}).items() if v is not None}
        for attempt in range(MAX_RETRIES + 1):
            try:
                resp = await self._http.request(method, url, params=clean_params or None, json=json)
            except httpx.TimeoutException as exc:
                raise FmcError("request to Security Cloud Control timed out") from exc
            except httpx.HTTPError as exc:
                raise FmcError(f"transport error talking to Security Cloud Control: {type(exc).__name__}") from exc
            if resp.status_code in RETRYABLE_STATUS and attempt < MAX_RETRIES:
                delay = self._retry_after(resp, attempt)
                await asyncio.sleep(delay)
                continue
            return self._parse(resp)
        raise FmcError("retries exhausted")  # pragma: no cover

    def _retry_after(self, resp: httpx.Response, attempt: int) -> float:
        header = resp.headers.get("Retry-After", "")
        try:
            return min(float(header), 30.0)
        except ValueError:
            return min(self._retry_backoff * (2**attempt), 30.0)

    @staticmethod
    def _parse(resp: httpx.Response) -> Any:
        body: Any
        if not resp.content:
            body = None
        else:
            try:
                body = resp.json()
            except ValueError:
                body = resp.text[:500]
        if resp.status_code >= 400:
            msg = {
                400: "bad request",
                401: "unauthorized: SCC API token is missing, expired or revoked",
                403: "forbidden: token's user lacks the privileges for this operation",
                404: "not found (or the tenant has no cdFMC provisioned)",
                409: "conflict",
                422: "unprocessable request",
                429: "rate limited by Security Cloud Control",
            }.get(resp.status_code, "request failed")
            raise FmcError(msg, status=resp.status_code, details=_error_details(body))
        return body

    async def inventory_managers(self, device_type: str = "CDFMC") -> dict[str, Any]:
        return await self._request(
            "GET", f"{self._base}/v1/inventory/managers", params={"q": f"deviceType:{device_type}"}
        )

    async def domain_uuid(self) -> str:
        if self._domain:
            return self._domain
        async with self._domain_lock:
            if self._domain:
                return self._domain
            data = await self.inventory_managers()
            items = (data or {}).get("items") or []
            if not items:
                raise FmcError("this Security Cloud Control tenant has no cloud-delivered FMC")
            domain = items[0].get("fmcDomainUid")
            if not domain:
                raise FmcError("cdFMC inventory record has no fmcDomainUid; set FMC_DOMAIN_UUID")
            self._domain = domain
            return domain

    async def fmc(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        json: Any = None,
    ) -> Any:
        domain = await self.domain_uuid()
        url = f"{self._base}/v1/cdfmc/api/fmc_config/v1/domain/{domain}/{clean_path(path)}"
        return await self._request(method, url, params=params, json=json)

    async def platform_get(self, path: str) -> Any:
        url = f"{self._base}/v1/cdfmc/api/fmc_platform/v1/{clean_path(path)}"
        return await self._request("GET", url)

    async def list_all(
        self,
        path: str,
        *,
        max_items: int = 100,
        expanded: bool = False,
        filter: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Page through an FMC collection until ``max_items`` or the end is reached."""
        max_items = max(1, max_items)
        page = min(max_items, FMC_MAX_PAGE)
        offset = 0
        items: list[Any] = []
        total: int | None = None
        while len(items) < max_items:
            params: dict[str, Any] = {
                "offset": offset,
                "limit": min(page, max_items - len(items)),
                "expanded": "true" if expanded else None,
                "filter": filter,
                **(extra or {}),
            }
            body = await self.fmc("GET", path, params=params) or {}
            batch = body.get("items") or []
            paging = body.get("paging") or {}
            if isinstance(paging.get("count"), int):
                total = paging["count"]
            items.extend(batch)
            if not batch or not paging.get("next"):
                break
            offset += len(batch)
        truncated = (total is not None and len(items) < total) or (
            total is None and len(items) >= max_items
        )
        out: dict[str, Any] = {"count": len(items), "items": strip_links(items[:max_items])}
        if total is not None:
            out["total"] = total
        if truncated:
            out["truncated"] = True
        return out


def _error_details(body: Any) -> Any:
    """Surface FMC's error messages without echoing arbitrary response bodies."""
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            msgs = [m.get("description") for m in error.get("messages", []) if isinstance(m, dict)]
            return {"category": error.get("category"), "messages": [m for m in msgs if m]}
        for key in ("message", "detail", "title"):
            if isinstance(body.get(key), str):
                return body[key]
        return None
    if isinstance(body, str):
        return body
    return None
