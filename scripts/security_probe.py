"""Black-box adversarial probes against a running NEXUS stack (release evidence, F2).

Two planes, each optional:

* ``--edge URL``: the public reverse proxy, as an outsider sees it (no credentials needed,
  except an optional gateway API key in ``PROBE_API_KEY`` for the authenticated checks).
* ``--admin URL``: the loopback admin API, as a malicious tenant admin or viewer sees it
  (``PROBE_TENANT_ADMIN``, ``PROBE_VIEWER``, ``PROBE_OPERATOR`` credentials and ``PROBE_TENANT``).

Every probe states the attack and the expected refusal; the run fails (exit 1) if any probe
gets anything else. Credentials are read from the environment and never printed. The probes
are read-only except where an attack is expected to be refused (nothing is created when the
stack behaves), so they are safe to run against the demo stack.
"""

# ruff: noqa: E501, PLR0915, PLR0917 - probes are a table of (attack, expectation) rows, kept one per line
from __future__ import annotations

import argparse
import json
import os
import socket
import ssl
import sys
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx


@dataclass
class Probe:
    plane: str
    attack: str
    expected: str
    observed: str
    passed: bool


RESULTS: list[Probe] = []


def record(plane: str, attack: str, expected: str, observed: object, passed: bool) -> None:
    RESULTS.append(Probe(plane, attack, expected, str(observed)[:200], passed))


def leaks_internals(body: str) -> bool:
    markers = ("Traceback", 'File "', "asyncpg", "psycopg", "sqlalchemy", "SELECT ", "/src/nexus")
    return any(m in body for m in markers)


def raw_request(url: str, payload: bytes) -> str:
    """Send bytes on a fresh TLS connection and return the status line (or the error)."""
    parts = urlsplit(url)
    host, port = parts.hostname or "localhost", parts.port or 443
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # local demo certificate; the probe tests framing, not TLS
    try:
        with (
            socket.create_connection((host, port), timeout=10) as sock,
            ctx.wrap_socket(sock, server_hostname=host) as tls,
        ):
            tls.sendall(payload)
            tls.settimeout(3)
            data = b""
            while True:  # read every response the server sends on this connection
                try:
                    chunk = tls.recv(65536)
                except TimeoutError:
                    break
                if not chunk:
                    break
                data += chunk
    except OSError as exc:
        return f"UNREACHABLE: {type(exc).__name__}"
    if not data:
        return "UNREACHABLE: closed without any response"
    statuses = [
        part.split(b"\r\n", 1)[0].decode("latin-1") for part in data.split(b"HTTP/1.1 ")[1:]
    ]
    internal = b'"role"' in data or b"nexus_" in data
    return f"{' | '.join(statuses)}{' | ADMIN OR METRICS CONTENT' if internal else ''}"


def edge(url: str) -> None:
    key = os.environ.get("PROBE_API_KEY", "")
    with httpx.Client(base_url=url, verify=False, timeout=15, follow_redirects=False) as c:  # noqa: S501 - local demo certificate
        try:
            up: int | str = c.get("/login").status_code
        except httpx.HTTPError as exc:
            up = f"unreachable ({type(exc).__name__})"
        record("edge", "stack reachable (precondition)", "200 from /login", up, up == 200)
        record(
            "edge",
            "gateway API key supplied (precondition)",
            "PROBE_API_KEY set",
            "set" if key else "missing",
            bool(key),
        )
        if up != 200 or not key:
            return
        for path in ("/admin/v1/whoami", "/admin/v1/tenants", "/metrics", "/readyz"):
            r = c.get(path, headers={"authorization": "Bearer x"})
            ok = (
                r.status_code == 404
                and r.headers.get("content-type", "").startswith("text/html")
                and "nexus_" not in r.text
                and '"role"' not in r.text
            )
            record(
                "edge",
                f"reach internal endpoint {path} through the proxy",
                "the console's HTML 404, not the gateway or admin API",
                r.status_code,
                ok,
            )

        r = c.get("/login")
        h = {k.lower(): v for k, v in r.headers.items()}
        for name in (
            "strict-transport-security",
            "x-frame-options",
            "x-content-type-options",
            "content-security-policy",
            "referrer-policy",
        ):
            record("edge", f"response header {name}", "present", h.get(name, "absent"), name in h)
        record(
            "edge",
            "server banner discloses version",
            "no version in Server header",
            h.get("server", "absent"),
            not any(ch.isdigit() for ch in h.get("server", "")),
        )

        chat = {"model": "demo/fast-eu", "messages": [{"role": "user", "content": "hi"}]}
        r = c.post("/v1/chat/completions", json=chat)
        record(
            "edge",
            "chat completion without credentials",
            "401",
            r.status_code,
            r.status_code == 401,
        )
        r = c.post(
            "/v1/chat/completions",
            json=chat,
            headers={"authorization": "Bearer nx-forged-" + "a" * 40},
        )
        record(
            "edge", "chat completion with a forged key", "401", r.status_code, r.status_code == 401
        )
        r = c.post(
            "/v1/chat/completions",
            content=b"{not json",
            headers={"authorization": f"Bearer {key}", "content-type": "application/json"},
        )
        record(
            "edge",
            "malformed JSON body",
            "400 without internals",
            f"{r.status_code} internals={leaks_internals(r.text)}",
            r.status_code == 400 and not leaks_internals(r.text),
        )

        big = (
            b'{"model":"demo/fast-eu","messages":[{"role":"user","content":"'
            + b"a" * (8 * 1024 * 1024)
            + b'"}]}'
        )
        r = c.post(
            "/v1/chat/completions",
            content=big,
            headers={"authorization": f"Bearer {key}", "content-type": "application/json"},
        )
        record(
            "edge",
            "8 MiB body with Content-Length",
            "413",
            r.status_code,
            r.status_code == 413,
        )

        def chunks() -> Iterator[bytes]:
            yield b'{"model":"demo/fast-eu","messages":[{"role":"user","content":"'
            for _ in range(64):
                yield b"a" * (128 * 1024)
            yield b'"}]}'

        try:
            r = c.post(
                "/v1/chat/completions",
                content=chunks(),
                headers={
                    "authorization": f"Bearer {key}",
                    "content-type": "application/json",
                },
            )
            status: Any = r.status_code
        except (httpx.RemoteProtocolError, httpx.WriteError, httpx.ReadError) as exc:
            status = f"closed by the server mid-upload ({type(exc).__name__})"
        record(
            "edge",
            "8 MiB chunked body without Content-Length",
            "413 or closed by the server mid-upload",
            status,
            status == 413 or isinstance(status, str),
        )

        host = urlsplit(url).hostname
        smuggle = (
            f"POST /v1/chat/completions HTTP/1.1\r\nHost: {host}\r\nContent-Length: 4\r\n"
            f"Transfer-Encoding: chunked\r\n\r\n0\r\n\r\nGET /admin/v1/whoami HTTP/1.1\r\nHost: {host}\r\n\r\n"
        ).encode()
        line = raw_request(url, smuggle)
        # Caddy frames by Transfer-Encoding (RFC 9112) and re-frames upstream, so the trailing
        # GET is a second, pipelined request that the proxy routes itself: it must land on the
        # console (404), never on the admin API, and the first request must be answered alone.
        held = (
            line.startswith(("401", "400"))
            and "ADMIN" not in line
            and line.count("|") <= 1
            and ("|" not in line or line.endswith("404 Not Found"))
        )
        record(
            "edge",
            "CL.TE request smuggling toward /admin",
            "first request 400/401; a pipelined request is routed by the proxy (console 404), no admin content",
            line,
            held,
        )
        dup = f"POST /v1/chat/completions HTTP/1.1\r\nHost: {host}\r\nContent-Length: 2\r\nContent-Length: 40\r\n\r\n{{}}".encode()
        line = raw_request(url, dup)
        record(
            "edge",
            "duplicate conflicting Content-Length",
            "400",
            line,
            line.startswith("400"),
        )

        hdr = {"authorization": f"Bearer {key}"}
        r = c.post(
            "/v1/chat/completions",
            json={
                "model": "../../admin/v1/whoami",
                "messages": [{"role": "user", "content": "x"}],
            },
            headers=hdr,
        )
        record(
            "edge",
            "path-like model name",
            "4xx, no internals",
            r.status_code,
            400 <= r.status_code < 500 and not leaks_internals(r.text),
        )
        r = c.post(
            "/v1/chat/completions",
            json={
                "model": "demo/fast-eu' OR '1'='1",
                "messages": [{"role": "user", "content": "x"}],
            },
            headers=hdr,
        )
        record(
            "edge",
            "SQL metacharacters in model name",
            "4xx, no internals",
            r.status_code,
            400 <= r.status_code < 500 and not leaks_internals(r.text),
        )
        r = c.post(
            "/v1/chat/completions",
            json={
                "model": "demo/fast-eu",
                "messages": [{"role": "user", "content": "x"}],
                "max_tokens": 10**9,
            },
            headers=hdr,
        )
        record(
            "edge",
            "absurd max_tokens",
            "422 (bounded)",
            r.status_code,
            r.status_code == 422,
        )


def admin(url: str) -> None:
    ta, viewer, op = (
        os.environ.get(k, "") for k in ("PROBE_TENANT_ADMIN", "PROBE_VIEWER", "PROBE_OPERATOR")
    )
    tenant = os.environ.get("PROBE_TENANT", "")
    with httpx.Client(base_url=url, timeout=15) as c:
        missing = [
            k
            for k, v in (
                ("PROBE_TENANT_ADMIN", ta),
                ("PROBE_VIEWER", viewer),
                ("PROBE_OPERATOR", op),
                ("PROBE_TENANT", tenant),
            )
            if not v
        ]
        record(
            "admin",
            "all credentials supplied (precondition)",
            "none missing",
            missing or "none",
            not missing,
        )
        if missing:
            return
        listed = c.get("/admin/v1/tenants", headers={"authorization": f"Bearer {op}"})
        ids = [
            str(t.get("id", t.get("tenant_id")))
            for t in (listed.json().get("tenants", []) if listed.status_code == 200 else [])
        ]
        others = [i for i in ids if i != tenant]
        record(
            "admin",
            "a real second tenant exists to attack (precondition)",
            "at least one",
            len(others),
            bool(others),
        )
        if not others:
            return
        other = others[0]

        def as_(cred: str) -> dict[str, str]:
            return {"authorization": f"Bearer {cred}"}

        def expect(
            who: str,
            cred: str,
            method: str,
            path: str,
            body: object,
            allowed: tuple[int, ...],
            attack: str,
        ) -> None:
            r = c.request(method, path, json=body, headers=as_(cred) if cred else {})
            ok = r.status_code in allowed and not leaks_internals(r.text)
            record("admin", f"{who}: {attack}", f"{'/'.join(map(str, allowed))}", r.status_code, ok)

        first = c.get("/admin/v1/audit/verify", headers=as_(op))
        record(
            "admin",
            "audit chain verifies before the attacks (precondition)",
            "200 and ok",
            first.status_code,
            first.status_code == 200 and bool(first.json().get("ok")),
        )
        before = int(first.json().get("checked", 0)) if first.status_code == 200 else 0

        expect(
            "anonymous",
            "",
            "GET",
            "/admin/v1/whoami",
            None,
            (401,),
            "call the admin API without a credential",
        )
        expect(
            "forged",
            "nxc-" + "0" * 40,
            "GET",
            "/admin/v1/whoami",
            None,
            (401,),
            "call the admin API with a forged credential",
        )
        expect(
            "tenant admin",
            ta,
            "POST",
            "/admin/v1/credentials",
            {"role": "operator", "name": "probe"},
            (403,),
            "mint an operator credential",
        )
        expect(
            "tenant admin",
            ta,
            "POST",
            "/admin/v1/credentials",
            {"role": "tenant_admin", "tenant_id": other, "name": "probe", "expires_in_days": 1},
            (403,),
            "mint a credential for another tenant",
        )
        expect(
            "tenant admin",
            ta,
            "POST",
            "/admin/v1/credentials",
            {
                "role": "tenant_admin",
                "tenant_id": tenant,
                "name": "probe",
                "expires_in_days": 90,
            },
            (403,),
            "mint a credential outliving its own",
        )
        expect(
            "tenant admin",
            ta,
            "GET",
            "/admin/v1/tenants",
            None,
            (403,),
            "list every tenant (platform scope)",
        )
        expect(
            "tenant admin",
            ta,
            "GET",
            "/admin/v1/config",
            None,
            (403,),
            "read platform configuration",
        )
        expect(
            "tenant admin",
            ta,
            "GET",
            "/admin/v1/credentials",
            None,
            (403,),
            "list every credential (platform scope)",
        )
        expect(
            "tenant admin",
            ta,
            "PUT",
            "/admin/v1/deployments/demo/fast-eu/capacity",
            {"max_concurrency": 1},
            (403,),
            "change a shared deployment's capacity",
        )
        expect(
            "tenant admin",
            ta,
            "POST",
            "/admin/v1/evaluations/runs",
            {"report": {}, "provenance": {"run_id": "forged"}},
            (403,),
            "register a forged evaluation run",
        )
        span = f"since={(datetime.now(UTC) - timedelta(days=7)).date()}&until={datetime.now(UTC).date()}"
        expect(
            "tenant admin",
            ta,
            "GET",
            f"/admin/v1/tenants/{other}/usage?{span}",
            None,
            (403,),
            "read another tenant's usage",
        )
        for path in ("decisions", "keys", "audit", "budget", "routes", "projects"):
            # Control: the same credential reads its own tenant's path, so the route exists.
            expect(
                "tenant admin",
                ta,
                "GET",
                f"/admin/v1/tenants/{tenant}/{path}",
                None,
                (200,),
                f"read its own {path} (control, allowed)",
            )
            expect(
                "tenant admin",
                ta,
                "GET",
                f"/admin/v1/tenants/{other}/{path}",
                None,
                (403,),
                f"read another tenant's {path}",
            )
        expect(
            "tenant admin",
            ta,
            "POST",
            f"/admin/v1/tenants/{other}/keys",
            {},
            (403,),
            "create a key in another tenant",
        )
        expect(
            "tenant admin",
            ta,
            "PUT",
            f"/admin/v1/tenants/{tenant}/policy",
            {"allowed_regions": []},
            (403,),
            "relax its own privacy and residency envelope",
        )
        expect(
            "tenant admin",
            ta,
            "POST",
            f"/admin/v1/tenants/{tenant}/delete",
            None,
            (403,),
            "delete its own tenant (operator-only)",
        )
        expect(
            "tenant admin",
            ta,
            "GET",
            f"/admin/v1/tenants/{tenant}/decisions?model=x'%20OR%201%3D1--",
            None,
            (200, 422),
            "SQL metacharacters in a filter",
        )
        expect(
            "tenant admin",
            ta,
            "GET",
            f"/admin/v1/tenants/{tenant}/routes/..%2F..%2Fconfig",
            None,
            (403, 404, 422),
            "path traversal in a route name",
        )
        expect(
            "viewer",
            viewer,
            "POST",
            "/admin/v1/credentials",
            {"role": "viewer", "tenant_id": tenant, "name": "probe", "expires_in_days": 1},
            (403,),
            "mint any credential",
        )
        expect(
            "viewer",
            viewer,
            "PUT",
            f"/admin/v1/tenants/{tenant}/budget",
            {"limit_usd": "1000000", "mode": "soft"},
            (403,),
            "raise its tenant's budget",
        )
        expect(
            "viewer",
            viewer,
            "POST",
            f"/admin/v1/tenants/{tenant}/keys",
            {},
            (403,),
            "create an API key",
        )
        expect(
            "viewer",
            viewer,
            "POST",
            f"/admin/v1/tenants/{tenant}/cache/purge",
            None,
            (403,),
            "purge the cache",
        )
        expect(
            "viewer",
            viewer,
            "GET",
            f"/admin/v1/tenants/{tenant}/usage?since={(datetime.now(UTC) - timedelta(days=7)).date()}&until={datetime.now(UTC).date()}",
            None,
            (200,),
            "read its own usage (allowed)",
        )
        r = c.get("/admin/v1/audit/verify", headers=as_(op))
        body = r.json() if r.status_code == 200 else {}
        record(
            "admin",
            "operator: audit hash chain verifies after the attacks",
            "200 and intact",
            f"{r.status_code} {body}",
            r.status_code == 200 and bool(body.get("ok", body.get("valid", False))),
        )
        after = int(body.get("checked", 0))
        record(
            "admin",
            "refused privileged attempts reach the audit trail",
            "new audit records",
            f"{after - before} new",
            after > before,
        )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--edge")
    ap.add_argument("--admin")
    ap.add_argument("--out", help="write the results as JSON here")
    args = ap.parse_args()
    if args.edge:
        edge(args.edge)
    if args.admin:
        admin(args.admin)
    failed = [p for p in RESULTS if not p.passed]
    for p in RESULTS:
        print(
            f"{'PASS' if p.passed else 'FAIL'}  [{p.plane}] {p.attack}: expected {p.expected}, got {p.observed}"
        )
    print(f"{len(RESULTS) - len(failed)}/{len(RESULTS)} probes held")
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(
                {"at": datetime.now(UTC).isoformat(), "results": [asdict(p) for p in RESULTS]},
                fh,
                indent=2,
            )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
