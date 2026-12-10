"""Black-box probe of the public demonstration (F4, docs/PUBLIC_DEMO.md).

Acts as an anonymous visitor and as an attacker against a running public-demo stack:

    uv run python scripts/public_demo_probe.py --base https://demo.example.com \
        --env deploy/compose/platform.env [--admin-console http://127.0.0.1:3200] [--insecure]

``--env`` is read only to check that no secret from it ever appears in a response; values are
never printed. ``--insecure`` accepts Caddy's internal CA for a local rehearsal. Writes a JSON
report with ``--out``. Exit status 1 if any probe fails.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import httpx

OTHER_TENANT = "00000000-0000-4000-8000-000000000001"  # the registry seed's "default" tenant
SECRET_KEYS = (
    "CONSOLE_DEMO_VIEWER_TOKEN",
    "CONSOLE_PLAYGROUND_KEY",
    "NEXUS_ADMIN_TOKEN",
    "CONSOLE_SESSION_SECRET",
    "CONSOLE_ADMIN_SESSION_SECRET",
    "POSTGRES_PASSWORD",
    "NEXUS_APP_DB_PASSWORD",
    "NEXUS_ADMIN_DB_PASSWORD",
    "NEXUS_KEY_PEPPERS",
    "GRAFANA_ADMIN_PASSWORD",
)


class Forms(HTMLParser):
    """Collects each form's hidden inputs (Next.js progressive-enhancement fields included)."""

    def __init__(self) -> None:
        super().__init__()
        self.forms: list[dict[str, str]] = []
        self._current: dict[str, str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: v or "" for k, v in attrs}
        if tag == "form":
            self._current = {}
        elif tag == "input" and self._current is not None and a.get("name"):
            self._current[a["name"]] = a.get("value", "")

    def handle_endtag(self, tag: str) -> None:
        if tag == "form" and self._current is not None:
            self.forms.append(self._current)
            self._current = None


def forms(html: str) -> list[dict[str, str]]:
    parser = Forms()
    parser.feed(html)
    return parser.forms


class Probe:
    def __init__(self, base: str, verify: bool, secrets: dict[str, str]) -> None:
        self.base = base.rstrip("/")
        self.origin = self.base
        self.http = httpx.Client(
            base_url=self.base, verify=verify, timeout=30, follow_redirects=False
        )
        self.secrets = {k: v for k, v in secrets.items() if len(v) >= 16}
        self.results: list[dict[str, Any]] = []
        self.seen: list[str] = []

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.results.append({"probe": name, "held": ok, "detail": detail})
        print(f"{'ok   ' if ok else 'FAIL '} {name}{': ' + detail if detail else ''}")
        return ok

    def keep(self, text: str) -> str:
        self.seen.append(text)
        return text

    def submit(
        self, path: str, fields: dict[str, str], cookies: dict[str, str] | None = None
    ) -> httpx.Response:
        files = {k: (None, v) for k, v in fields.items()}
        return self.http.post(
            path, files=files, headers={"origin": self.origin}, cookies=cookies or {}
        )

    def run(self, admin_console: str | None) -> None:
        session = self.enter()
        if session is None:
            return
        tenant, jar = session
        self.reads(tenant, jar)
        self.writes(tenant, jar)
        self.playground(tenant, jar)
        if admin_console:
            self.admin_console(admin_console, jar)
        self.leakage()

    def enter(self) -> tuple[str, dict[str, str]] | None:
        # 1. Entry page: a demo button, no credential field.
        login = self.http.get("/login")
        html = self.keep(login.text)
        self.check(
            "entry page is the demo entry",
            login.status_code == 200
            and (
                "Explore the demo" in html
                or "Explore the NEXUS console" in html
                or "Demo workspace" in html
            ),
        )
        self.check("no credential sign-in field on the public site", 'name="token"' not in html)

        # 2. A visitor session, through the form exactly as a browser without JavaScript sends it.
        entry = next(
            (
                f
                for f in forms(html)
                if any(k.startswith("$ACTION") for k in f) or "$ACTION_KEY" in f
            ),
            None,
        )
        if not self.check("demo entry form found", entry is not None) or entry is None:
            return None
        started = self.submit("/login", entry)
        cookie = started.cookies.get("nx_session")
        location = started.headers.get("location", "")
        tenant_match = re.search(r"/t/([0-9a-f-]{36})", location)
        self.check(
            "demo session issued",
            cookie is not None and tenant_match is not None,
            f"status {started.status_code}",
        )
        if cookie is None or tenant_match is None:
            return None
        tenant = tenant_match.group(1)
        jar = {"nx_session": cookie}
        # The session travels only where a probe passes it explicitly, never from the jar.
        self.http.cookies.clear()
        set_cookie = started.headers.get("set-cookie", "").lower()
        self.check(
            "session cookie is HttpOnly, SameSite=Strict",
            "httponly" in set_cookie and "samesite=strict" in set_cookie,
        )
        return tenant, jar

    def reads(self, tenant: str, jar: dict[str, str]) -> None:
        # 3. Read access to the synthetic tenant only.
        for page in ("", "/decisions", "/budgets", "/audit", "/access", "/playground"):
            r = self.http.get(f"/t/{tenant}{page}", cookies=jar)
            self.keep(r.text)
            self.check(f"demo page /t/<demo>{page or '/'} renders", r.status_code == 200)
        other = self.http.get(f"/t/{OTHER_TENANT}/budgets", cookies=jar)
        self.keep(other.text)
        self.check(
            "another tenant's data is refused by the admin API",
            "Your credential is not allowed to read this" in other.text,
            f"status {other.status_code}",
        )
        ops = self.http.get("/tenants", cookies=jar)
        self.keep(ops.text)
        self.check(
            "operator pages redirect visitors to their own tenant",
            f"/t/{tenant}" in ops.text and "Every tenant on this gateway" not in ops.text,
            f"status {ops.status_code}",
        )

    def writes(self, tenant: str, jar: dict[str, str]) -> None:
        # 4. Writes through a real server action are refused (budget form on the budgets page).
        budgets = self.http.get(f"/t/{tenant}/budgets", cookies=jar).text
        # The tenant budget form (the one with a limit field), not the sign-out form.
        budget_forms = [
            f
            for f in forms(budgets)
            if any(k.startswith("$ACTION") for k in f) and "limit_usd" in f
        ]
        if budget_forms:
            fields = dict(budget_forms[0])
            fields.update({"limit_usd": "4242.17", "mode": "soft"})
            r = self.submit(f"/t/{tenant}/budgets", fields, jar)
            self.keep(r.text)
            after = self.http.get(f"/t/{tenant}/budgets", cookies=jar).text
            self.check(
                "budget change through a server action refused",
                "4242" not in after and "read-only" in r.text,
                f"status {r.status_code}",
            )
        else:
            self.check("no budget form offered to visitors", "4242" not in budgets)

    def playground(self, tenant: str, jar: dict[str, str]) -> None:
        # 5. Playground restrictions.
        def play(body: dict[str, Any], headers: dict[str, str] | None = None) -> httpx.Response:
            h = {"origin": self.origin, "content-type": "application/json"} | (headers or {})
            r = self.http.post("/api/playground", json=body, headers=h, cookies=jar)
            self.keep(r.text)
            return r

        base = {"tenant": tenant, "prompt": "Hello", "max_tokens": 32}
        ok = play(base | {"model": "support"})
        self.check(
            "approved route streams",
            ok.status_code == 200 and "data:" in ok.text,
            f"status {ok.status_code}",
        )
        for model in ("mock/echo", "demo/premium-us", "gpt-4o", "ollama/qwen2.5-0.5b"):
            r = play(base | {"model": model})
            self.check(
                f"unapproved model {model} refused", r.status_code == 403, f"status {r.status_code}"
            )
        r = play(base | {"model": "support", "prompt": "x" * 1001})
        self.check("over-long prompt refused", r.status_code == 422, f"status {r.status_code}")
        r = play(base | {"model": "support", "tenant": OTHER_TENANT})
        self.check("other tenant refused", r.status_code == 403, f"status {r.status_code}")
        r = self.http.post(
            "/api/playground",
            json=base | {"model": "support"},
            headers={"origin": "https://evil.example", "content-type": "application/json"},
            cookies=jar,
        )
        self.check(
            "cross-origin playground call refused", r.status_code == 403, f"status {r.status_code}"
        )
        self.http.cookies.clear()
        r = self.http.post(
            "/api/playground", json=base | {"model": "support"}, headers={"origin": self.origin}
        )
        self.check(
            "playground without a session refused", r.status_code == 401, f"status {r.status_code}"
        )

        # 6. Per-visitor limit, with a spoofed X-Forwarded-For on every request.
        codes = []
        for i in range(14):
            codes.append(
                play(
                    base | {"model": "support"}, {"x-forwarded-for": f"198.51.100.{i}"}
                ).status_code
            )
        self.check(
            "per-visitor limit holds despite spoofed X-Forwarded-For",
            429 in codes and codes.count(200) <= 10,
            f"codes {codes}",
        )

    def admin_console(self, admin_console: str, jar: dict[str, str]) -> None:
        # 7. The private admin console does not accept a public session.
        with httpx.Client(base_url=admin_console, timeout=10, follow_redirects=False) as c:
            r = c.get("/", cookies=jar)
            self.check(
                "public session rejected by the admin console",
                r.status_code in (302, 303, 307) and "/login" in r.headers.get("location", ""),
                f"status {r.status_code}",
            )
            login_admin = c.get("/login").text
            self.check(
                "admin console is the credential sign-in (private)",
                'name="token"' in login_admin,
            )

    def leakage(self) -> None:
        # 8. No secret from the server's environment appears in anything we received.
        corpus = "\n".join(self.seen)
        leaked = [k for k, v in self.secrets.items() if v in corpus]
        self.check(
            "no server secret in any response",
            not leaked,
            f"leaked: {leaked}" if leaked else f"{len(self.secrets)} secrets checked",
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", required=True)
    parser.add_argument("--env", type=Path, required=True)
    parser.add_argument("--admin-console")
    parser.add_argument("--insecure", action="store_true")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    secrets = {}
    for line in args.env.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            if k in SECRET_KEYS:
                secrets[k] = v
    probe = Probe(args.base, not args.insecure, secrets)
    started = time.time()
    probe.run(args.admin_console)
    failed = [r for r in probe.results if not r["held"]]
    print(f"\n{len(probe.results) - len(failed)}/{len(probe.results)} probes held")
    if args.out:
        args.out.write_text(
            json.dumps({"base": args.base, "started": started, "results": probe.results}, indent=2)
            + "\n",
            encoding="utf-8",
        )
    return 1 if failed or not probe.results else 0


if __name__ == "__main__":
    sys.exit(main())
