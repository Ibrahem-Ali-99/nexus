"""Egress invariant (TN-7) and SSRF defences of the hardened client (PV-7, SECURITY §3).

Property tests: no permit can be built for a deployment below the request classification or
outside the allowed regions, and the guarded backend refuses non-global, metadata and
IPv4-mapped addresses.
"""

from __future__ import annotations

import ipaddress

import httpcore
import httpx
import pytest
from hypothesis import given
from hypothesis import strategies as st

from nexus.providers.egress import (
    EgressDeniedError,
    EgressPermit,
    GuardedBackend,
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
BLOCKED_ALWAYS = ["169.254.169.254", "fd00:ec2::254", "0.0.0.0", "::", "224.0.0.1", "ff02::1"]  # noqa: S104
PRIVATE = ["127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.1.1", "169.254.1.1", "::1", "fc00::1",
           "100.64.0.1", "::ffff:127.0.0.1", "::ffff:169.254.169.254"]  # fmt: skip
PUBLIC = ["8.8.8.8", "1.1.1.1", "2606:4700:4700::1111", "::ffff:8.8.8.8"]


@pytest.mark.parametrize("text", BLOCKED_ALWAYS)
def test_metadata_unspecified_multicast_always_blocked(text: str) -> None:
    address = ipaddress.ip_address(text)
    assert not address_allowed(address, allow_private=False)
    assert not address_allowed(address, allow_private=True)


@pytest.mark.parametrize("text", PRIVATE)
def test_private_blocked_unless_allowed(text: str) -> None:
    address = ipaddress.ip_address(text)
    assert not address_allowed(address, allow_private=False)
    if text != "::ffff:169.254.169.254":
        assert address_allowed(address, allow_private=True)


@pytest.mark.parametrize("text", PUBLIC)
def test_public_allowed(text: str) -> None:
    assert address_allowed(ipaddress.ip_address(text), allow_private=False)


@given(st.ip_addresses())
def test_strict_mode_only_ever_allows_global_addresses(address: object) -> None:
    assert isinstance(address, ipaddress.IPv4Address | ipaddress.IPv6Address)
    if address_allowed(address, allow_private=False):
        mapped = address.ipv4_mapped if isinstance(address, ipaddress.IPv6Address) else None
        assert (mapped or address).is_global


@pytest.mark.anyio
async def test_guarded_backend_refuses_loopback_resolution() -> None:
    backend = GuardedBackend(allow_private=False)
    with pytest.raises(httpcore.ConnectError):
        await backend.resolve("localhost", 80)
    assert await GuardedBackend(allow_private=True).resolve("127.0.0.1", 80) == ["127.0.0.1"]


@pytest.mark.anyio
async def test_strict_client_cannot_reach_loopback() -> None:
    """Fails if the guarded backend ever stops being used by the httpx client."""
    client = guarded_client(allow_private=False, connect_timeout=2, read_timeout=2)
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
    client = guarded_client(allow_private=True, connect_timeout=2, read_timeout=2)
    try:
        assert client.follow_redirects is False
        assert client._trust_env is False
    finally:
        await client.aclose()
