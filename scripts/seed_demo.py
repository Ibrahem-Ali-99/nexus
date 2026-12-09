"""Seed the labelled demo environment (Part D): a synthetic tenant with real traffic.

Everything here runs locally against the mock provider; nothing calls a paid API. The tenant is
named ``demo-synthetic`` and the console marks every page of it as synthetic. Numbers it
produces describe the mock, not any real model, and are never MEASURED benchmark results.

What it creates (idempotent; re-running reuses the tenant and adds more traffic):

* ``demo/*`` deployments on the mock (operator-owned rows, like the registry seed), chosen so
  that the constraint filter has something to show: a region outside the tenant's residency,
  a public-tier model excluded for restricted requests, an unpriced model, a small context
  window, and a deployment that always fails (503) so fallback is visible;
* the tenant, two projects, API keys, budgets (hard and soft), rate limits;
* three evaluation runs executed through the demo gateway with the M7 runner, registered,
  and used as activation evidence (ADR-025): route ``support`` v1 and v2 are activated on
  passing evidence; v3 (always-failing) is refused on its regression;
* a shadow policy, cache-eligible repeats, a rate-limited burst and a budget stop;
* tenant-admin and viewer credentials for the console (valid 7 days; earlier ones revoked),
  written with the playground key to ``.demo/secrets.env`` (owner-only, git-ignored), never
  printed.

Prerequisites: the migrated Compose stack, the mock provider on 127.0.0.1:9100
(``python -m nexus.providers.mock --port 9100``) and the gateway with the activation gate on,
started with the same environment. A clean git tree (the runner refuses dirty trees).

    uv run --env-file <env> python scripts/seed_demo.py \\
        --gateway http://127.0.0.1:18080 --admin http://127.0.0.1:18081
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import asyncpg
import httpx

ROOT = Path(__file__).resolve().parents[1]
DEMO_DIR = ROOT / ".demo"  # git-ignored: demo run artefacts never mix with benchmarks/results
TENANT = "demo-synthetic"
MOCK = "http://127.0.0.1:9100/v1"
MANIFEST = ROOT / "benchmarks/datasets/mock-smoke-v1/manifest.json"

# alias: (upstream, tier, region, context window, capabilities, price in/out per Mtok or None)
DEPLOYMENTS: dict[str, tuple[str, str, str, int, list[str], tuple[str, str] | None]] = {
    "demo/private-local": (
        "mock-echo:tokens=4",
        "restricted",
        "local",
        32768,
        ["tools"],
        ("1.00", "2.00"),
    ),
    "demo/fast-eu": ("mock-echo:tokens=4", "public", "eu", 4096, [], ("0.20", "0.80")),
    "demo/premium-us": (
        "mock-echo:tokens=4,ttft=60",
        "public",
        "us",
        131072,
        ["tools"],
        ("3.00", "15.00"),
    ),
    "demo/flaky-local": (
        "mock-echo:status=503",
        "restricted",
        "local",
        32768,
        ["tools"],
        ("0.50", "1.00"),
    ),
    "demo/unpriced-local": ("mock-echo:tokens=4", "restricted", "local", 32768, [], None),
}
PRICES = {
    a: {"input_per_mtok": float(p[0]), "output_per_mtok": float(p[1])}
    for a, (_, _, _, _, _, p) in DEPLOYMENTS.items()
    if p
}
ALL = list(DEPLOYMENTS)

ROUTE_V1 = {"strategy": "static", "candidates": ["demo/private-local"]}
# Every candidate an evaluated route may pick needs a price; the unpriced deployment is shown
# through direct requests instead (excluded as no_price).
ROUTE_V2 = {"strategy": "cheapest", "candidates": [a for a in ALL if DEPLOYMENTS[a][5]]}
ROUTE_V3 = {"strategy": "static", "candidates": ["demo/flaky-local"]}


class Admin:
    def __init__(self, base: str, token: str) -> None:
        self.http = httpx.AsyncClient(
            base_url=base, headers={"authorization": f"Bearer {token}"}, timeout=30
        )

    async def call(
        self,
        method: str,
        path: str,
        ok: tuple[int, ...] = (200, 201, 204),
        **kw: Any,  # noqa: ANN401
    ) -> httpx.Response:
        r = await self.http.request(method, path, **kw)
        if r.status_code not in ok:
            msg = f"{method} {path}: {r.status_code} {r.text[:300]}"
            raise SystemExit(msg)
        return r


async def deployments(owner: asyncpg.Connection) -> None:
    for alias, (upstream, tier, region, window, caps, price) in DEPLOYMENTS.items():
        row = await owner.fetchrow(
            "SELECT id FROM nexus.model_deployment WHERE tenant_id IS NULL AND alias = $1", alias
        )
        if row is not None:
            continue
        deployment_id = uuid.uuid4()
        await owner.execute(
            "INSERT INTO nexus.model_deployment (id, tenant_id, alias, provider, upstream_model, "
            "endpoint, privacy_tier, tier_attested_by, region, context_window, max_output_tokens, "
            "capabilities, allow_private_network) VALUES ($1, NULL, $2, 'openai_compatible', $3, "
            "$4, $5, 'demo seed (local mock, no egress)', $6, $7, 1024, $8, true)",
            deployment_id,
            alias,
            upstream,
            MOCK,
            tier,
            region,
            window,
            caps,
        )
        if price is not None:
            await owner.execute(
                "INSERT INTO nexus.price (deployment_id, effective_from, input_per_mtok, "
                "output_per_mtok) VALUES ($1, now() - interval '1 day', $2::numeric, $3::numeric)",
                deployment_id,
                price[0],
                price[1],
            )


async def tenant(admin: Admin) -> str:
    listing = (await admin.call("GET", "/admin/v1/tenants?limit=200")).json()["tenants"]
    found = next((t for t in listing if t["name"] == TENANT and t["status"] == "active"), None)
    if found is not None:
        return str(found["id"])
    r = await admin.call(
        "POST",
        "/admin/v1/tenants",
        json={"name": TENANT, "classification_floor": "public", "allowed_regions": ["eu", "local"]},
    )
    return str(r.json()["id"])


async def setup(admin: Admin, t: str) -> dict[str, Any]:
    base = f"/admin/v1/tenants/{t}"
    projects = {
        p["name"]: p["id"] for p in (await admin.call("GET", f"{base}/projects")).json()["projects"]
    }
    for name in ("support-assistant", "analytics-batch", "evaluation"):
        if name not in projects:
            projects[name] = (
                await admin.call("POST", f"{base}/projects", json={"name": name})
            ).json()["id"]

    async def key(project: str, **extra: Any) -> dict[str, str]:  # noqa: ANN401
        r = await admin.call("POST", f"{base}/keys", json={"project_id": projects[project]} | extra)
        return {"id": str(r.json()["id"]), "key": str(r.json()["key"])}

    keys = {
        "support": await key("support-assistant"),
        "restricted": await key("support-assistant", classification_floor="restricted"),
        "analytics": await key("analytics-batch"),
        "burst": await key("analytics-batch"),
        "tight": await key("analytics-batch"),
        "eval": await key("evaluation"),
    }
    await admin.call("PUT", f"{base}/budget", json={"limit_usd": "2.00", "mode": "hard"})
    await admin.call(
        "PUT",
        f"{base}/projects/{projects['analytics-batch']}/budget",
        json={"limit_usd": "0.0002", "mode": "soft", "soft_alert_ratio": "0.5"},
    )
    await admin.call(
        "PUT",
        f"{base}/keys/{keys['tight']['id']}/budget",
        json={"limit_usd": "0.00005", "mode": "hard"},
    )
    await admin.call(
        "PUT", f"{base}/limits", json={"requests_per_minute": 600, "max_concurrency": 32}
    )
    await admin.call(
        "PUT", f"{base}/keys/{keys['burst']['id']}/limits", json={"requests_per_minute": 5}
    )
    return {"projects": projects, "keys": keys}


def run_experiment(
    name: str, arms: list[dict[str, Any]], baseline: str, gateway: str, eval_key: str
) -> dict[str, Any]:
    """Runs the M7 runner through the demo gateway and returns {report, provenance}."""
    DEMO_DIR.mkdir(exist_ok=True)
    config = {
        "name": name,
        "dataset": "mock-smoke@v1",
        "evaluator": {"name": "exact_match"},
        "executor": "endpoint",
        "endpoint": gateway,
        "budget": {
            "max_requests": 400,
            "max_cost_usd": 0.5,
            "concurrency": 4,
            "timeout_seconds": 10,
        },
        "prices": PRICES,
        "arms": arms,
        "baseline": baseline,
        "seed": 20261209,
        "resamples": 1000,
        "thresholds": {"max_quality_drop": 0.02, "max_error_rate": 0.10},
    }
    path = DEMO_DIR / f"{name}.json"
    path.write_text(json.dumps(config, indent=2), encoding="utf-8")
    results = DEMO_DIR / "results"
    before = set(results.glob("*")) if results.exists() else set()
    subprocess.run(
        [
            sys.executable,
            "-m",
            "nexus.evaluation.experiments",
            "run",
            str(path),
            "--manifest",
            str(MANIFEST),
            "--results-dir",
            str(results),
        ],
        check=False,
        env=os.environ | {"NEXUS_EVAL_API_KEY": eval_key},
        cwd=ROOT,
    )
    created = sorted(set(results.glob("*")) - before)
    if not created:
        msg = f"experiment {name} produced no run directory"
        raise SystemExit(msg)
    run = created[-1]
    return {
        "report": json.loads((run / "report.json").read_text(encoding="utf-8")),
        "provenance": json.loads((run / "provenance.json").read_text(encoding="utf-8")),
    }


async def register(admin: Admin, run: dict[str, Any]) -> str:
    r = await admin.call("POST", "/admin/v1/evaluations/runs", ok=(201, 409), json=run)
    return str(run["provenance"]["run_id"]) if r.status_code == 409 else str(r.json()["run_id"])


async def routes_and_gate(admin: Admin, t: str, gateway: str, eval_key: str) -> dict[str, Any]:
    """v1 and v2 go live on passing evidence; v3 is refused. Resumes from the active version."""
    base = f"/admin/v1/tenants/{t}"

    async def versions() -> list[dict[str, Any]]:
        r = await admin.call("GET", f"{base}/routes/support", ok=(200, 404))
        return list(r.json()["versions"]) if r.status_code == 200 else []

    def same(stored: dict[str, Any], definition: dict[str, Any]) -> bool:
        # The API stores the normalised definition (defaults filled in).
        return all(stored.get(k) == v for k, v in definition.items())

    def active() -> dict[str, Any] | None:
        return next((v["definition"] for v in current if v["active"]), None)

    def is_active(definition: dict[str, Any]) -> bool:
        live = active()
        return live is not None and same(live, definition)

    async def evidence(name: str, arms: list[dict[str, Any]], baseline: str) -> str:
        return await register(admin, run_experiment(name, arms, baseline, gateway, eval_key))

    async def go_live(definition: dict[str, Any], run_id: str) -> None:
        body = {"name": "support", "definition": definition, "activate": True}
        await admin.call("POST", f"{base}/routes", json=body | {"evaluation_run_id": run_id})

    result: dict[str, Any] = {}
    current = await versions()
    if active() is None:
        reference = {"name": "reference", "model": "demo/private-local"}
        run = await evidence(
            "demo-support-v1",
            [reference, {"name": "static-private", "route": ROUTE_V1}],
            "reference",
        )
        await go_live(ROUTE_V1, run)
        result["v1"] = run
        current = await versions()
    if is_active(ROUTE_V1):
        arms = [{"name": "current", "route": ROUTE_V1}, {"name": "cheapest", "route": ROUTE_V2}]
        run = await evidence("demo-support-v2", arms, "current")
        await go_live(ROUTE_V2, run)
        result["v2"] = run
        current = await versions()
    if is_active(ROUTE_V2) and not any(same(v["definition"], ROUTE_V3) for v in current):
        arms = [{"name": "current", "route": ROUTE_V2}, {"name": "flaky-only", "route": ROUTE_V3}]
        run = await evidence("demo-support-v3", arms, "current")
        created = await admin.call(
            "POST", f"{base}/routes", json={"name": "support", "definition": ROUTE_V3}
        )
        refused = await admin.call(
            "POST",
            f"{base}/routes/support/activate",
            ok=(409,),
            json={"version": created.json()["version"], "evaluation_run_id": run},
        )
        result["v3_refused"] = refused.json()["detail"]
    return result


async def shadow(admin: Admin, t: str) -> None:
    base = f"/admin/v1/tenants/{t}"
    listing = (await admin.call("GET", f"{base}/shadow-policies")).json()
    if any(s["name"] == "private-only" for s in listing["shadow_policies"]):
        return
    await admin.call(
        "POST",
        f"{base}/shadow-policies",
        json={
            "name": "private-only",
            "target_route": "support",
            "definition": ROUTE_V1,
            "sample_rate": 0.5,
            "max_decisions": 500,
            "expires_in_days": 14,
        },
    )


async def traffic(gateway: str, keys: dict[str, dict[str, str]]) -> dict[str, int]:
    outcomes: dict[str, int] = {}
    slots = asyncio.Semaphore(8)  # below the tenant's concurrency limit (32)

    async def send(key: str, body: dict[str, Any]) -> None:
        async with slots, httpx.AsyncClient(timeout=30) as http:
            r = await http.post(
                f"{gateway}/v1/chat/completions",
                headers={"authorization": f"Bearer {keys[key]['key']}"},
                json=body,
            )
        label = f"{key}:{r.status_code}"
        outcomes[label] = outcomes.get(label, 0) + 1

    def chat(model: str, text: str, **extra: Any) -> dict[str, Any]:  # noqa: ANN401
        return {
            "model": model,
            "messages": [{"role": "user", "content": text}],
            "max_tokens": 16,
        } | extra

    jobs = []
    for i in range(24):  # the active route: cheapest eligible, fallback past the failing one
        jobs.append(send("support", chat("support", f"Demo support question {i}.")))
    for i in range(12):  # restricted data: public-tier and foreign-region models drop out
        jobs.append(
            send(
                "restricted",
                chat(
                    "support", f"Restricted case note {i}.", nexus={"classification": "restricted"}
                ),
            )
        )
    for i in range(6):  # a tool request: models without the capability drop out
        jobs.append(
            send(
                "support",
                chat(
                    "support",
                    f"Look up order {i}.",
                    tools=[
                        {
                            "type": "function",
                            "function": {"name": "lookup", "parameters": {"type": "object"}},
                        }
                    ],
                ),
            )
        )
    for i in range(8):  # direct model requests, incl. one outside the tenant's regions
        jobs.append(send("analytics", chat(ALL[i % len(ALL)], f"Batch row {i}.")))
    for _ in range(6):  # identical temperature-0 requests: cache hits when the cache is on
        jobs.append(send("analytics", chat("demo/private-local", "Cached summary.", temperature=0)))
    await asyncio.gather(*jobs)
    for i in range(8):  # a burst past the key's 5 requests/minute
        await send("burst", chat("demo/fast-eu", f"Burst {i}."))
    for i in range(6):  # a key with a tiny hard budget
        await send("tight", chat("demo/private-local", f"Budgeted {i}."))
    return outcomes


async def credentials(
    admin: Admin, t: str, roles: tuple[str, ...] = ("tenant_admin", "viewer"), days: int = 7
) -> dict[str, str]:
    """Issue fresh console credentials, revoking the ones an earlier seed run issued."""
    listed = await admin.call("GET", "/admin/v1/credentials", params={"tenant_id": t})
    for c in listed.json()["credentials"]:
        if str(c["name"]).startswith("demo console ") and c.get("revoked_at") is None:
            await admin.call("POST", f"/admin/v1/credentials/{c['id']}/revoke")
    # Platform-wide e2e operator credentials from earlier runs (no tenant) go too.
    listed = await admin.call("GET", "/admin/v1/credentials")
    for c in listed.json()["credentials"]:
        if c["name"] == "demo e2e operator" and c.get("revoked_at") is None:
            await admin.call("POST", f"/admin/v1/credentials/{c['id']}/revoke")
    out = {}
    for role in roles:
        r = await admin.call(
            "POST",
            "/admin/v1/credentials",
            json={
                "role": role,
                "tenant_id": t,
                "name": f"demo console {role}",
                "expires_in_days": days,
            },
        )
        out[role] = r.json()["token"]
    return out


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--gateway", default="http://127.0.0.1:18080")
    parser.add_argument("--admin", default="http://127.0.0.1:18081")
    parser.add_argument("--traffic-only", action="store_true")
    parser.add_argument(
        "--secrets",
        type=Path,
        default=Path(".demo/secrets.env"),
        help="file for the demo credentials (git-ignored; default .demo/secrets.env)",
    )
    parser.add_argument(
        "--operator-credential",
        action="store_true",
        help="also issue a 1-day operator credential into the secrets file (CI end-to-end tests)",
    )
    parser.add_argument(
        "--public-demo",
        action="store_true",
        help="prepare the tenant for the public read-only demo: pin it to the mock deployments, "
        "lower its limits, and issue only a viewer credential (valid --viewer-days) for the "
        "public console (docs/PUBLIC_DEMO.md)",
    )
    parser.add_argument("--viewer-days", type=int, default=30, help="public demo viewer validity")
    parser.add_argument(
        "--history-days",
        type=int,
        default=27,
        help="days of labelled synthetic history to generate before today (0: none; needs "
        "NEXUS_DATABASE_URL, the serving role; see scripts/seed_history.py)",
    )
    return parser.parse_args()


async def main() -> int:
    args = parse_args()
    for name in ("NEXUS_OWNER_DATABASE_URL", "NEXUS_ADMIN_TOKEN"):
        if not os.environ.get(name):
            print(f"{name} is required", file=sys.stderr)
            return 2
    admin = Admin(args.admin, os.environ["NEXUS_ADMIN_TOKEN"])
    owner = await asyncpg.connect(os.environ["NEXUS_OWNER_DATABASE_URL"])
    try:
        await deployments(owner)
    finally:
        await owner.close()
    t = await tenant(admin)
    state = await setup(admin, t)
    summary: dict[str, Any] = {"tenant_id": t, "synthetic": True}
    if not args.traffic_only:
        summary["gate"] = await routes_and_gate(
            admin, t, args.gateway, state["keys"]["eval"]["key"]
        )
        await shadow(admin, t)
    summary["traffic"] = await traffic(args.gateway, state["keys"])
    if args.history_days and os.environ.get("NEXUS_DATABASE_URL"):
        import seed_history  # noqa: PLC0415 (a sibling script, imported only when used)
        from nexus.store.db import Database  # noqa: PLC0415

        db = await Database.connect(os.environ["NEXUS_DATABASE_URL"], max_size=4)
        try:
            summary["history"] = await seed_history.backfill(
                db, uuid.UUID(t), days=args.history_days, seed=7
            )
        finally:
            await db.close()
    extra: dict[str, str] = {}
    if args.public_demo:
        if not 1 <= args.viewer_days <= 90:
            print("--viewer-days must be between 1 and 90", file=sys.stderr)
            return 2
        await public_demo(admin, t)
        tokens = await credentials(admin, t, roles=("viewer",), days=args.viewer_days)
        extra["CONSOLE_DEMO_VIEWER_TOKEN"] = tokens["viewer"]
        extra["CONSOLE_DEMO_MODELS"] = ",".join(PUBLIC_DEMO_MODELS)
        summary["public_demo"] = {"models": PUBLIC_DEMO_MODELS, "limits": PUBLIC_DEMO_LIMITS}
    else:
        tokens = await credentials(admin, t)
    if args.operator_credential:
        r = await admin.call(
            "POST",
            "/admin/v1/credentials",
            json={"role": "operator", "name": "demo e2e operator", "expires_in_days": 1},
        )
        extra["DEMO_OPERATOR_CREDENTIAL"] = str(r.json()["token"])
    path = write_secrets(
        args.secrets,
        {
            "DEMO_TENANT_ID": t,
            **(
                {}
                if args.public_demo
                else {
                    "DEMO_TENANT_ADMIN_CREDENTIAL": tokens["tenant_admin"],
                    "DEMO_VIEWER_CREDENTIAL": tokens["viewer"],
                }
            ),
            # The console playground's server-held key: a key of the demo tenant only.
            "CONSOLE_PLAYGROUND_TENANT": t,
            "CONSOLE_PLAYGROUND_KEY": state["keys"]["support"]["key"],
        }
        | extra,
    )
    summary["secrets_file"] = str(path)
    print(json.dumps(summary, indent=2))
    # Never printed: terminal scrollback, shell logs and CI output keep whatever is printed.
    print(f"\nConsole credentials and the playground key were written to {path}.", file=sys.stderr)
    print("Owner-only on POSIX; on Windows the file inherits the folder's ACL.", file=sys.stderr)
    return 0


# Public demo: what visitors may name in the playground (the live route and two mock
# deployments that answer), and the tenant's limits; the gateway enforces both independently.
PUBLIC_DEMO_MODELS = ["support", "demo/fast-eu", "demo/private-local"]
PUBLIC_DEMO_LIMITS = {"requests_per_minute": 120, "max_concurrency": 8}


async def public_demo(admin: Admin, t: str) -> None:
    """Pin the demo tenant to the seeded mock deployments and lower its limits. Runs after the
    seed traffic, which needs the higher limits. The allow-list is enforced by the gateway on
    every attempt (ADR-013): even a route edited to name another model cannot reach it."""
    base = f"/admin/v1/tenants/{t}"
    await admin.call("PUT", f"{base}/allowed-models", json={"allowed_models": list(DEPLOYMENTS)})
    await admin.call("PUT", f"{base}/limits", json=PUBLIC_DEMO_LIMITS)


def write_secrets(path: Path, values: dict[str, str]) -> Path:
    """Write KEY=value lines, creating the file 0600 so it is never group/world-readable."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.chmod(path, 0o600)  # also when the file already existed (no effect on Windows ACLs)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("# Demo secrets from scripts/seed_demo.py. Git-ignored: do not commit or share.\n")
        f.writelines(f"{k}={v}\n" for k, v in values.items())
    return path


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
