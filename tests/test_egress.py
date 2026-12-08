"""Egress invariant (TN-7) and SSRF defences of the hardened client (PV-7, SECURITY §3).

Property tests: no permit can be built for a deployment below the request classification or
outside the allowed regions, and the guarded backend refuses non-global, metadata and
IPv4-mapped addresses.
"""

from __future__ import annotations

import ipaddress

import anyio
import httpcore
import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from nexus.providers.egress import (
    EgressDeniedError,
    EgressPermit,
    GuardedBackend,
    Reach,
    address_allowed,
    guarded_client,
)
from nexus.tiers import PrivacyTier, egress_allowed

tiers = st.sampled_from(list(PrivacyTier))
regions = st.sampled_from(["eu", "us", "local", "ap"])
region_lists = st.lists(regions, max_size=3, unique=True).map(tuple)


@given(deployment_tier=tiers, classification=tiers, region=regions, allowed=region_lists)
def test_permit_exists_iff_egress_allowed(
    deployment_tier: PrivacyTier,
    classification: PrivacyTier,
    region: str,
    allowed: tuple[str, ...],
) -> None:
    def build() -> EgressPermit:
        return EgressPermit(
            endpoint="https://api.example.com/v1",
            upstream_model="m",
            deployment_tier=deployment_tier,
            deployment_region=region,
            classification=classification,
            allowed_regions=allowed,
        )

    expected = deployment_tier.rank >= classification.rank and (not allowed or region in allowed)
    assert (
        egress_allowed(
            deployment_tier=deployment_tier,
            deployment_region=region,
            classification=classification,
            allowed_regions=allowed,
        )
        is expected
    )
    if expected:
        assert build().upstream_model == "m"
    else:
        with pytest.raises(EgressDeniedError):
            build()


@pytest.mark.parametrize(
    ("endpoint", "allow_private"),
    [
        ("ftp://example.com", False),
        ("api.example.com/v1", False),
        ("http://api.example.com/v1", False),  # plain http only for private deployments
        ("https://user:pass@api.example.com/v1", False),
        ("https://user:pass@api.example.com/v1", True),
    ],
)
def test_permit_rejects_bad_endpoints(endpoint: str, allow_private: bool) -> None:
    with pytest.raises(EgressDeniedError):
        EgressPermit(
            endpoint=endpoint,
            upstream_model="m",
            deployment_tier=PrivacyTier.RESTRICTED,
            deployment_region="local",
            classification=PrivacyTier.PUBLIC,
            allowed_regions=(),
            allow_private_network=allow_private,
        )


def test_permit_repr_hides_api_key() -> None:
    permit = EgressPermit(
        endpoint="https://api.example.com/v1",
        upstream_model="m",
        deployment_tier=PrivacyTier.PUBLIC,
        deployment_region="eu",
        classification=PrivacyTier.PUBLIC,
        allowed_regions=(),
        api_key="sk-secret-value",
    )
    assert "sk-secret-value" not in repr(permit)


# Address literals (data, not bind addresses).
BLOCKED_ALWAYS = [
    "169.254.169.254",
    "169.254.170.2",
    "169.254.1.1",
    "fd00:ec2::254",
    "fe80::1",
    "100.100.100.200",
    "0.0.0.0",  # noqa: S104 (address data, not a bind address)
    "::",
    "224.0.0.1",
    "ff02::1",
    "255.255.255.255",
    "240.0.0.1",
    # metadata reached through IPv6 embeddings of 169.254.169.254
    "::ffff:169.254.169.254",
    "64:ff9b::a9fe:a9fe",
    "2002:a9fe:a9fe::1",
    "::a9fe:a9fe",
    "2001:0:4136:e378:8000:63bf:5601:5601",  # Teredo whose client is 169.254.169.254 (~bits)
    "64:ff9b:1::a9fe:a9fe",  # local-use NAT64
]
PRIVATE = ["127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.1.1", "::1", "fc00::1",
           "100.64.0.1", "::ffff:127.0.0.1",
           "64:ff9b::a00:5",  # NAT64 to 10.0.0.5
           "2002:a00:5::1",  # 6to4 of 10.0.0.5
           "::a00:5"]  # IPv4-compatible 10.0.0.5  # fmt: skip
PUBLIC = ["8.8.8.8", "1.1.1.1", "2606:4700:4700::1111", "::ffff:8.8.8.8",
          "64:ff9b::808:808", "2002:808:808::1"]  # fmt: skip
ALL_REACHES = list(Reach)


@pytest.mark.parametrize("text", BLOCKED_ALWAYS)
@pytest.mark.parametrize("reach", ALL_REACHES)
def test_metadata_link_local_reserved_always_blocked(text: str, reach: Reach) -> None:
    assert not address_allowed(ipaddress.ip_address(text), reach=reach)


@pytest.mark.parametrize("text", PRIVATE)
def test_private_reachable_only_by_private_clients(text: str) -> None:
    address = ipaddress.ip_address(text)
    assert not address_allowed(address, reach=Reach.PUBLIC)
    assert address_allowed(address, reach=Reach.PRIVATE)
    assert address_allowed(address, reach=Reach.PRIVATE_ONLY)


@pytest.mark.parametrize("text", PUBLIC)
def test_public_never_reachable_over_plain_http(text: str) -> None:
    address = ipaddress.ip_address(text)
    assert address_allowed(address, reach=Reach.PUBLIC)
    assert address_allowed(address, reach=Reach.PRIVATE)
    assert not address_allowed(address, reach=Reach.PRIVATE_ONLY)


def test_legacy_boolean_matches_reach() -> None:
    for text in PRIVATE + PUBLIC + BLOCKED_ALWAYS:
        address = ipaddress.ip_address(text)
        assert address_allowed(address, allow_private=False) == address_allowed(
            address, reach=Reach.PUBLIC
        )
        assert address_allowed(address, allow_private=True) == address_allowed(
            address, reach=Reach.PRIVATE
        )


def _destinations(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Where a packet to ``address`` may end up: the address and any IPv4 it embeds.

    Written independently of the implementation, from the RFCs: mapped (RFC 4291), compatible
    (RFC 4291), NAT64 (RFC 6052), 6to4 (RFC 3056) and Teredo (RFC 4380).
    """
    if isinstance(address, ipaddress.IPv4Address):
        return [address]
    value = int(address)
    found: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = [address]
    low32 = ipaddress.IPv4Address(value & 0xFFFFFFFF)
    if value >> 32 == 0xFFFF or (value >> 32 == 0 and value > 1):
        found.append(low32)
    if value >> 32 == 0x0064FF9B0000000000000000:
        found.append(low32)
    if value >> 112 == 0x2002:
        found.append(ipaddress.IPv4Address((value >> 80) & 0xFFFFFFFF))
    if value >> 96 == 0x20010000:
        found.append(ipaddress.IPv4Address((value >> 64) & 0xFFFFFFFF))
        found.append(ipaddress.IPv4Address(~value & 0xFFFFFFFF))
    return found


LINK_LOCAL_V4 = ipaddress.ip_network("169.254.0.0/16")

# Plain ip_addresses() rarely hits the tunnelled forms; weight them explicitly.
ADDRESSES = st.one_of(
    st.ip_addresses(),
    *(
        st.ip_addresses(network=network)
        for network in (
            "::ffff:0:0/96", "::/96", "64:ff9b::/96", "64:ff9b:1::/48", "2002::/16",
            "2001::/32", "fe80::/10", "fc00::/7", "169.254.0.0/16", "10.0.0.0/8",
            "127.0.0.0/8", "100.64.0.0/10",
        )
    ),
)  # fmt: skip
SECURITY_PROPERTY = settings(max_examples=3000, deadline=None)


def _final(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """The destinations that decide: the embedded IPv4 when present, else the address."""
    destinations = _destinations(address)
    return destinations[1:] or destinations


def _routable_global(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Global per IANA; for IPv6 only 2000::/3 is allocated as global unicast (RFC 4291)."""
    if isinstance(address, ipaddress.IPv6Address):
        return address.is_global and int(address) >> 125 == 0b001
    return address.is_global


@SECURITY_PROPERTY
@given(ADDRESSES)
def test_public_reach_never_lands_on_a_non_global_destination(address: object) -> None:
    assert isinstance(address, ipaddress.IPv4Address | ipaddress.IPv6Address)
    if address_allowed(address, reach=Reach.PUBLIC):
        for destination in _final(address):
            assert _routable_global(destination), destination


@SECURITY_PROPERTY
@given(ADDRESSES)
def test_no_reach_ever_lands_on_link_local_metadata(address: object) -> None:
    assert isinstance(address, ipaddress.IPv4Address | ipaddress.IPv6Address)
    for reach in Reach:
        if address_allowed(address, reach=reach):
            for destination in _destinations(address):
                assert not (destination.version == 4 and destination in LINK_LOCAL_V4)
                assert not destination.is_multicast
                assert not destination.is_unspecified


@SECURITY_PROPERTY
@given(ADDRESSES)
def test_plain_http_reach_never_lands_on_a_global_destination(address: object) -> None:
    assert isinstance(address, ipaddress.IPv4Address | ipaddress.IPv6Address)
    if address_allowed(address, reach=Reach.PRIVATE_ONLY):
        assert not any(_routable_global(d) for d in _final(address))


@pytest.mark.anyio
async def test_guarded_backend_refuses_loopback_resolution() -> None:
    backend = GuardedBackend(reach=Reach.PUBLIC)
    with pytest.raises(httpcore.ConnectError):
        await backend.resolve("localhost", 80)
    assert await GuardedBackend(reach=Reach.PRIVATE).resolve("127.0.0.1", 80) == ["127.0.0.1"]


@pytest.mark.anyio
async def test_guarded_backend_refuses_mixed_public_and_private_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def resolver(host: str, port: int, **_: object) -> list[tuple[object, ...]]:
        return [(0, 0, 0, "", ("8.8.8.8", port)), (0, 0, 0, "", ("10.0.0.1", port))]

    monkeypatch.setattr(anyio, "getaddrinfo", resolver)
    with pytest.raises(httpcore.ConnectError, match="blocked"):
        await GuardedBackend(reach=Reach.PUBLIC).resolve("rebind.example", 443)
    with pytest.raises(httpcore.ConnectError, match="blocked"):
        await GuardedBackend(reach=Reach.PRIVATE_ONLY).resolve("rebind.example", 80)


@pytest.mark.anyio
async def test_strict_client_cannot_reach_loopback() -> None:
    """Fails if the guarded backend ever stops being used by the httpx client."""
    client = guarded_client(reach=Reach.PUBLIC, connect_timeout=2, read_timeout=2)
    try:
        with pytest.raises(httpx.ConnectError, match="blocked"):
            await client.get("http://127.0.0.1:9/")
    finally:
        await client.aclose()


@pytest.mark.anyio
async def test_client_never_follows_redirects_or_reads_proxy_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    client = guarded_client(reach=Reach.PRIVATE, connect_timeout=2, read_timeout=2)
    try:
        assert client.follow_redirects is False
        assert client._trust_env is False
    finally:
        await client.aclose()
