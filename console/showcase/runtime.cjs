// Build-time runtime for the static showcase, loaded with NODE_OPTIONS=--require.
//
// The console reads everything through the admin API at NEXUS_ADMIN_URL. In the showcase build
// that API does not exist: this preload answers those requests from a recorded snapshot of the
// synthetic demo tenant (replay), or, once, records the snapshot from a local rehearsal stack
// through `docker exec` (record). It also freezes the clock at the snapshot time, so the date
// windows the pages compute match the recorded data. Nothing here ships to the browser.
"use strict";
const fs = require("node:fs");
const path = require("node:path");
const { execFileSync } = require("node:child_process");

const mode = process.env.SHOWCASE_MODE; // "record" | "replay"
if (mode === "record" || mode === "replay") {
  const ADMIN = "http://127.0.0.1:8081";
  const dir = process.env.SHOWCASE_FIXTURES;
  const now = Date.parse(process.env.SHOWCASE_NOW ?? "");
  if (!dir || Number.isNaN(now)) throw new Error("SHOWCASE_FIXTURES and SHOWCASE_NOW are required");

  const RealDate = Date;
  class FrozenDate extends RealDate {
    constructor(...args) {
      if (args.length === 0) super(now);
      else super(...args);
    }
    static now() {
      return now;
    }
  }
  FrozenDate.parse = RealDate.parse;
  FrozenDate.UTC = RealDate.UTC;
  globalThis.Date = FrozenDate;

  const snapshot = mode === "replay" ? JSON.parse(fs.readFileSync(path.join(dir, "snapshot.json"), "utf8")) : null;
  const realFetch = globalThis.fetch;

  function record(pathAndQuery) {
    // The request runs inside the rehearsal gateway with its own operator token, which never
    // leaves the container; only the response body comes back.
    const container = process.env.SHOWCASE_GATEWAY_CONTAINER ?? "nexus-pubdemo-gateway-1";
    const script =
      "import httpx,os,sys,json;" +
      "r=httpx.get('http://127.0.0.1:8081'+sys.argv[1],headers={'authorization':'Bearer '+os.environ['NEXUS_ADMIN_TOKEN']},timeout=20);" +
      "print(json.dumps({'status':r.status_code,'body':r.text}))";
    const out = execFileSync("docker", ["exec", container, "python", "-c", script, pathAndQuery], {
      encoding: "utf8",
      env: { ...process.env, MSYS_NO_PATHCONV: "1" },
    });
    const entry = JSON.parse(out);
    fs.appendFileSync(path.join(dir, "recorded.jsonl"), JSON.stringify({ path: pathAndQuery, ...entry }) + "\n");
    return entry;
  }

  globalThis.fetch = async function showcaseFetch(input, init) {
    const url = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    if (!url.startsWith(ADMIN)) return realFetch(input, init);
    const method = (init?.method ?? "GET").toUpperCase();
    if (method !== "GET") {
      return new Response(JSON.stringify({ detail: "the static showcase does not change anything" }), { status: 403 });
    }
    const key = url.slice(ADMIN.length);
    const entry = mode === "record" ? record(key) : snapshot[key];
    if (!entry) {
      fs.appendFileSync(path.join(dir, "misses.txt"), key + "\n");
      return new Response(JSON.stringify({ detail: "not in the showcase snapshot" }), { status: 404 });
    }
    return new Response(entry.body, { status: entry.status, headers: { "content-type": "application/json" } });
  };
}
