"""Hardened egress for every outbound call (PV-7, TN-7, SECURITY §3.1 and §3.2).

* :class:`EgressPermit` re-checks the egress invariant (privacy tier and region) when it is
  constructed, so an adapter cannot be handed a target that violates it, whichever code path
  built the call.
* :class:`GuardedBackend` resolves the host, validates **every** resolved address and connects
  to a validated IP (no second resolution, so DNS rebinding cannot swap the address); TLS still
  uses the original hostname for SNI and certificate checks.
* The client never follows redirects and ignores proxy environment variables.
"""

from __future__ import annotations

import ipaddress
import socket
import ssl
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import anyio
import certifi
import httpcore
import httpx

from nexus.tiers import PrivacyTier, egress_allowed

# Always refused, even for operator-allow-listed private deployments.
METADATA_ADDRESSES = frozenset(
    {ipaddress.ip_address("169.254.169.254"), ipaddress.ip_address("fd00:ec2::254")}
)


class EgressDeniedError(Exception):
    """An outbound call was refused by the egress policy (never retried, never relaxed)."""


@dataclass(frozen=True)
class EgressPermit:
    """Authorisation for one upstream call. Construction enforces the egress invariant."""

    endpoint: str
    upstream_model: str
    deployment_tier: PrivacyTier
    deployment_region: str
    classification: PrivacyTier
    allowed_regions: tuple[str, ...]
    allow_private_network: bool = False
    api_key: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not egress_allowed(
            deployment_tier=self.deployment_tier,
            deployment_region=self.deployment_region,
            classification=self.classification,
            allowed_regions=self.allowed_regions,
        ):
            msg = "egress below the request classification or outside its allowed regions"
            raise EgressDeniedError(msg)
        parts = urlsplit(self.endpoint)
        if parts.scheme not in {"https", "http"} or not parts.hostname:
            msg = "endpoint must be an absolute http(s) URL"
            raise EgressDeniedError(msg)
        if parts.scheme == "http" and not self.allow_private_network:
            msg = "plain http is allowed only for operator-approved private deployments"
            raise EgressDeniedError(msg)
        if parts.username or parts.password:
            msg = "credentials in endpoint URLs are not allowed"
            raise EgressDeniedError(msg)


def address_allowed(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address, *, allow_private: bool
) -> bool:
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if address in METADATA_ADDRESSES or address.is_unspecified or address.is_multicast:
        return False
    if allow_private:
        return True
    return address.is_global


class GuardedBackend(httpcore.AsyncNetworkBackend):
    """Resolve, validate every address, connect to a validated IP."""

    def __init__(self, *, allow_private: bool) -> None:
        self._inner = httpcore.AnyIOBackend()
        self._allow_private = allow_private

    async def resolve(self, host: str, port: int) -> list[str]:
        try:
            infos = await anyio.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as error:
            raise httpcore.ConnectError(str(error)) from error
        addresses = sorted({str(info[4][0]) for info in infos})
        if not addresses:
            msg = f"no addresses for {host}"
            raise httpcore.ConnectError(msg)
        for text in addresses:
            if not address_allowed(ipaddress.ip_address(text), allow_private=self._allow_private):
                msg = "egress to a blocked address range"
                raise httpcore.ConnectError(msg)
        return addresses

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        addresses = await self.resolve(host, port)
        last: Exception | None = None
        for address in addresses:
            try:
                return await self._inner.connect_tcp(
                    address, port, timeout, local_address, socket_options
                )
            except httpcore.ConnectError as error:
                last = error
        raise httpcore.ConnectError(str(last))

    async def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options: Iterable[Any] | None = None
    ) -> httpcore.AsyncNetworkStream:
        msg = "unix sockets are not an egress path"
        raise httpcore.ConnectError(msg)

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def guarded_client(
    *,
    allow_private: bool,
    connect_timeout: float,
    read_timeout: float,
    max_connections: int = 200,
) -> httpx.AsyncClient:
    """The single egress client factory. One client per private-network allowance."""
    transport = httpx.AsyncHTTPTransport(retries=0)
    # httpx has no public hook for the network backend; replace its pool with one using the
    # guarded backend. Covered by tests that fail if this ever stops taking effect.
    transport._pool = httpcore.AsyncConnectionPool(
        ssl_context=ssl.create_default_context(cafile=certifi.where()),
        max_connections=max_connections,
        max_keepalive_connections=max_connections,
        keepalive_expiry=30.0,
        network_backend=GuardedBackend(allow_private=allow_private),
    )
    return httpx.AsyncClient(
        transport=transport,
        follow_redirects=False,
        trust_env=False,
        timeout=httpx.Timeout(read_timeout, connect=connect_timeout),
    )
