"""Hardened egress for every outbound call (PV-7, TN-7, SECURITY §3.1 and §3.2).

* :class:`EgressPermit` re-checks the egress invariant (privacy tier and region) when it is
  constructed, so an adapter cannot be handed a target that violates it, whichever code path
  built the call.
* :class:`GuardedBackend` resolves the host, validates **every** resolved address and connects
  to a validated IP (no second resolution, so DNS rebinding cannot swap the address); TLS still
  uses the original hostname for SNI and certificate checks.
* The client never follows redirects and ignores proxy environment variables.

Address policy (:func:`address_allowed`): IPv4 addresses embedded in IPv6 (mapped, compatible,
NAT64, 6to4, Teredo) are unwrapped and checked as IPv4; link-local, metadata, multicast,
reserved and unspecified ranges are refused in every mode. :class:`Reach` decides the rest:
public deployments reach only global unicast addresses; operator-approved private deployments
may also reach private ranges; plain-http deployments reach **only** non-global addresses, so
plaintext can never leave the private network.
"""

from __future__ import annotations

import ipaddress
import socket
import ssl
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from urllib.parse import urlsplit

import anyio
import certifi
import httpcore
import httpx

from nexus.tiers import PrivacyTier, egress_allowed

# Always refused, even for operator-allow-listed private deployments. Link-local covers the
# common cloud metadata endpoints (169.254.169.254, ECS 169.254.170.2); the rest are listed.
ALWAYS_BLOCKED_NETWORKS = tuple(
    ipaddress.ip_network(n)
    for n in (
        "169.254.0.0/16",  # IPv4 link-local, cloud metadata
        "fe80::/10",  # IPv6 link-local
        "fd00:ec2::254/128",  # AWS IMDS over IPv6
        "100.100.100.200/32",  # Alibaba Cloud metadata
        "0.0.0.0/8",  # "this network"
        "240.0.0.0/4",  # reserved, incl. broadcast
        "64:ff9b:1::/48",  # local-use NAT64: embedding position is site-specific
    )
)
METADATA_ADDRESSES = frozenset(
    {ipaddress.ip_address("169.254.169.254"), ipaddress.ip_address("fd00:ec2::254")}
)
NAT64_WELL_KNOWN = ipaddress.ip_network("64:ff9b::/96")
IPV4_COMPATIBLE = ipaddress.ip_network("::/96")
GLOBAL_UNICAST_V6 = ipaddress.ip_network("2000::/3")

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


class Reach(StrEnum):
    """Which addresses one egress client may connect to."""

    PUBLIC = "public"  # global unicast only (default for every deployment)
    PRIVATE = "private"  # global or private (operator-approved deployments, TLS)
    PRIVATE_ONLY = "private_only"  # non-global only (operator-approved plain-http deployments)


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


def embedded_ipv4(address: ipaddress.IPv6Address) -> tuple[ipaddress.IPv4Address, ...]:
    """IPv4 addresses an IPv6 address carries (and may be translated or tunnelled to)."""
    if address.ipv4_mapped is not None:
        return (address.ipv4_mapped,)
    if address in NAT64_WELL_KNOWN or (address in IPV4_COMPATIBLE and int(address) > 1):
        return (ipaddress.IPv4Address(int(address) & 0xFFFFFFFF),)
    if address.sixtofour is not None:
        return (address.sixtofour,)
    if address.teredo is not None:
        server, client = address.teredo
        return (server, client)
    return ()


def _blocked_always(address: IPAddress) -> bool:
    return (
        address.is_unspecified
        or address.is_multicast
        or (address.is_reserved and isinstance(address, ipaddress.IPv4Address))
        or any(address.version == n.version and address in n for n in ALWAYS_BLOCKED_NETWORKS)
    )


def _is_global(address: IPAddress) -> bool:
    if isinstance(address, ipaddress.IPv6Address):
        return address.is_global and address in GLOBAL_UNICAST_V6
    return address.is_global


def address_allowed(
    address: IPAddress, *, allow_private: bool | None = None, reach: Reach | None = None
) -> bool:
    """Whether a client of ``reach`` may connect to ``address`` (see the module docstring)."""
    if reach is None:
        reach = Reach.PRIVATE if allow_private else Reach.PUBLIC
    if _blocked_always(address):
        return False
    if isinstance(address, ipaddress.IPv6Address):
        inner = embedded_ipv4(address)
        if inner:
            # Translated or tunnelled: the IPv4 destination decides; every one must pass.
            return all(address_allowed(v4, reach=reach) for v4 in inner)
    if reach is Reach.PRIVATE:
        return True
    if reach is Reach.PRIVATE_ONLY:
        return not _is_global(address)
    return _is_global(address)


class GuardedBackend(httpcore.AsyncNetworkBackend):
    """Resolve, validate every address, connect to a validated IP."""

    def __init__(self, *, reach: Reach) -> None:
        self._inner = httpcore.AnyIOBackend()
        self._reach = reach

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
            if not address_allowed(ipaddress.ip_address(text), reach=self._reach):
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
    reach: Reach,
    connect_timeout: float,
    read_timeout: float,
    max_connections: int = 200,
) -> httpx.AsyncClient:
    """The single egress client factory: one client per :class:`Reach`.

    Waiting for a free pooled connection is bounded by the connect timeout, not the (long)
    read timeout, so pool exhaustion fails fast with 503 instead of queueing for minutes.
    """
    transport = httpx.AsyncHTTPTransport(retries=0)
    # httpx has no public hook for the network backend; replace its pool with one using the
    # guarded backend. Covered by tests that fail if this ever stops taking effect.
    transport._pool = httpcore.AsyncConnectionPool(
        ssl_context=ssl.create_default_context(cafile=certifi.where()),
        max_connections=max_connections,
        max_keepalive_connections=max_connections,
        keepalive_expiry=30.0,
        network_backend=GuardedBackend(reach=reach),
    )
    return httpx.AsyncClient(
        transport=transport,
        follow_redirects=False,
        trust_env=False,
        timeout=httpx.Timeout(read_timeout, connect=connect_timeout, pool=connect_timeout),
    )
