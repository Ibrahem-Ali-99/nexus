"""M1 acceptance check A2: the official OpenAI SDK through the gateway to a local Ollama model.

Usage: ``uv run --env-file <env> python scripts/acceptance_a2.py [--model qwen2.5:0.5b]``

Needs a running Ollama (``ollama serve``) with the model pulled, the Compose Postgres/PgBouncer
stack, ``NEXUS_OWNER_DATABASE_URL``, ``NEXUS_DATABASE_URL``, ``NEXUS_KEY_PEPPERS`` and
``NEXUS_ADMIN_TOKEN``. Registers a global deployment ``local/ollama`` (operator-owned, private
network allowed, price 0), starts ``python -m nexus.serve``, issues a key through the admin API,
runs a non-streaming and a streaming completion with the SDK, and checks the ledger rows.
Prints a log suitable for the M1 report; exits non-zero if any check fails.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import subprocess
import sys
import time
import uuid

import asyncpg
import httpx
from openai import OpenAI
from openai.types.chat import ChatCompletionMessageParam

ALIAS = "local/ollama"
TENANT = uuid.UUID("00000000-0000-4000-8000-000000000001")  # the seeded tenant
GATEWAY_PORT, ADMIN_PORT = 18090, 18091


async def ensure_deployment(owner_url: str, model: str) -> None:
    connection = await asyncpg.connect(owner_url)
    try:
        await connection.execute(
            "DELETE FROM nexus.price WHERE deployment_id IN (SELECT id FROM "
            "nexus.model_deployment WHERE tenant_id IS NULL AND alias = $1)",
            ALIAS,
        )
        await connection.execute(
            "DELETE FROM nexus.model_deployment WHERE tenant_id IS NULL AND alias = $1", ALIAS
        )
        deployment_id = uuid.uuid4()
        await connection.execute(
            "INSERT INTO nexus.model_deployment (id, alias, provider, upstream_model, endpoint, "
            "privacy_tier, region, context_window, max_output_tokens, allow_private_network) "
            "VALUES ($1, $2, 'openai_compatible', $3, 'http://127.0.0.1:11434/v1', "
            "'restricted', 'local', 32000, 512, true)",
            deployment_id,
            ALIAS,
            model,
        )
        await connection.execute(
            "INSERT INTO nexus.price (deployment_id, effective_from, input_per_mtok, "
            "output_per_mtok) VALUES ($1, now() - interval '1 day', 0, 0)",
            deployment_id,
        )
    finally:
        await connection.close()


async def ledger_rows(owner_url: str, ids: list[str]) -> list[asyncpg.Record]:
    connection = await asyncpg.connect(owner_url)
    try:
        for _ in range(50):
            rows = await connection.fetch(
                "SELECT id, stream, status, in_tokens, out_tokens, usage_estimated "
                "FROM nexus.request_log WHERE id = ANY($1::uuid[]) ORDER BY stream",
                ids,
            )
            if len(rows) == len(ids):
                return rows
            await asyncio.sleep(0.1)
        return list(rows)
    finally:
        await connection.close()


def check(name: str, ok: bool, failures: list[str]) -> None:
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}")
    if not ok:
        failures.append(name)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="qwen2.5:0.5b")
    args = parser.parse_args()
    owner_url = os.environ["NEXUS_OWNER_DATABASE_URL"]
    admin_token = os.environ["NEXUS_ADMIN_TOKEN"]
    version = httpx.get("http://127.0.0.1:11434/api/version", timeout=5).json()["version"]
    print(f"A2: OpenAI SDK -> NEXUS gateway -> Ollama {version}, model {args.model}")
    asyncio.run(ensure_deployment(owner_url, args.model))
    env = dict(os.environ) | {
        "NEXUS_GATEWAY_PORT": str(GATEWAY_PORT),
        "NEXUS_ADMIN_PORT": str(ADMIN_PORT),
    }
    gateway = subprocess.Popen([sys.executable, "-m", "nexus.serve"], env=env)
    failures: list[str] = []
    try:
        for _ in range(100):
            try:
                if httpx.get(f"http://127.0.0.1:{GATEWAY_PORT}/readyz").status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.1)
        created = httpx.post(
            f"http://127.0.0.1:{ADMIN_PORT}/admin/v1/tenants/{TENANT}/keys",
            headers={"authorization": f"Bearer {admin_token}"},
            json={},
            timeout=10,
        )
        created.raise_for_status()
        client = OpenAI(
            base_url=f"http://127.0.0.1:{GATEWAY_PORT}/v1", api_key=created.json()["key"]
        )
        messages: list[ChatCompletionMessageParam] = [
            {"role": "user", "content": "Reply with one short sentence about the sea."}
        ]

        raw = client.chat.completions.with_raw_response.create(
            model=ALIAS,
            messages=messages,
            max_tokens=40,
        )
        completion = raw.parse()
        text = completion.choices[0].message.content or ""
        check("non-stream: 200 with assistant text", bool(text.strip()), failures)
        check("non-stream: usage reported", completion.usage is not None, failures)
        ids = [raw.headers["x-nexus-request-id"]]

        streamed = client.chat.completions.with_raw_response.create(
            model=ALIAS, messages=messages, max_tokens=40, stream=True
        )
        ids.append(streamed.headers["x-nexus-request-id"])
        pieces = [
            chunk.choices[0].delta.content or "" for chunk in streamed.parse() if chunk.choices
        ]
        check("stream: content chunks received", len([p for p in pieces if p]) > 1, failures)

        rows = asyncio.run(ledger_rows(owner_url, ids))
        check("ledger: one row per request", len(rows) == 2, failures)
        for row in rows:
            kind = "stream" if row["stream"] else "non-stream"
            print(
                f"    {kind}: status={row['status']} in={row['in_tokens']} "
                f"out={row['out_tokens']} estimated={row['usage_estimated']}"
            )
            check(
                f"ledger {kind}: ok with provider usage",
                row["status"] == "ok" and not row["usage_estimated"] and row["out_tokens"] > 0,
                failures,
            )
    finally:
        gateway.terminate()
        gateway.wait(timeout=30)
    print("A2 PASS" if not failures else f"A2 FAIL: {failures}")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
