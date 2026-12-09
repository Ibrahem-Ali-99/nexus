// Builds the static showcase of the NEXUS console for GitHub Pages:
//   node showcase/build.mjs            replay the committed snapshot (CI, Pages)
//   node showcase/build.mjs --record   record a new snapshot from the local rehearsal stack
//
// The production console (src/) is never modified. The build copies it into .showcase/, removes
// what needs a server (proxy, route handler), swaps in showcase/overrides/ (simulated actions, no
// sign-in, the showcase banner), applies the few text transforms below (each must match exactly
// once, so a change to the console fails this build instead of drifting), and runs `next build`
// with output: "export". Admin API reads are answered at build time by showcase/runtime.cjs.
import { execFileSync, spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const consoleDir = path.resolve(here, "..");
const work = path.join(consoleDir, ".showcase");
const fixtures = path.join(here, "fixtures");
const recording = process.argv.includes("--record");
const basePath = process.env.SHOWCASE_BASE_PATH ?? "/nexus";

function die(message) {
  console.error(`showcase: ${message}`);
  process.exit(1);
}

// ---- snapshot metadata ----------------------------------------------------------------------
const metaFile = path.join(fixtures, "meta.json");
let meta;
if (recording) {
  const container = process.env.SHOWCASE_GATEWAY_CONTAINER ?? "nexus-pubdemo-gateway-1";
  const script =
    "import httpx,os,json;" +
    "r=httpx.get('http://127.0.0.1:8081/admin/v1/tenants?limit=200',headers={'authorization':'Bearer '+os.environ['NEXUS_ADMIN_TOKEN']});" +
    "print(json.dumps([t for t in r.json()['tenants'] if t['name'].startswith('demo-')]))";
  const tenants = JSON.parse(execFileSync("docker", ["exec", container, "python", "-c", script], { encoding: "utf8" }));
  if (tenants.length !== 1) die(`expected one synthetic demo tenant, found ${tenants.length}`);
  meta = { tenant: tenants[0].id, capturedAt: new Date().toISOString() };
  fs.rmSync(path.join(fixtures, "recorded.jsonl"), { force: true });
} else {
  if (!fs.existsSync(metaFile)) die("no snapshot; run with --record against the rehearsal stack first");
  meta = JSON.parse(fs.readFileSync(metaFile, "utf8"));
}
fs.rmSync(path.join(fixtures, "misses.txt"), { force: true });

// ---- workspace --------------------------------------------------------------------------------
fs.rmSync(work, { recursive: true, force: true });
fs.mkdirSync(work, { recursive: true });
for (const item of ["src", "package.json", "tsconfig.json", "postcss.config.mjs", "next-env.d.ts"]) {
  const from = path.join(consoleDir, item);
  if (fs.existsSync(from)) fs.cpSync(from, path.join(work, item), { recursive: true });
}
fs.symlinkSync(path.join(consoleDir, "node_modules"), path.join(work, "node_modules"), "junction");
const src = path.join(work, "src");
fs.rmSync(path.join(src, "proxy.ts"));
fs.rmSync(path.join(src, "app", "api"), { recursive: true });
fs.cpSync(path.join(here, "overrides"), src, { recursive: true });

function edit(file, find, replace) {
  const p = path.join(src, file);
  const text = fs.readFileSync(p, "utf8");
  const count = text.split(find).length - 1;
  if (count !== 1) die(`${file}: expected one match for ${JSON.stringify(find.slice(0, 60))}, found ${count}`);
  fs.writeFileSync(p, text.replace(find, () => replace));
}
function append(file, text) {
  fs.appendFileSync(path.join(src, file), text);
}

// The session: an operator view of the synthetic tenant, with no cookie and no credential.
edit(
  "lib/admin.ts",
  "export async function currentSession(): Promise<Session | null> {",
  `export async function currentSession(): Promise<Session | null> {
  if (process.env.SHOWCASE_MODE) {
    return { token: "showcase", role: "operator", tenantId: process.env.SHOWCASE_TENANT ?? null, kind: "showcase", expiresAt: Date.now() + 3_600_000 };
  }`,
);
// Reads happen once, at build time: a no-store fetch would make every page dynamic.
edit("lib/admin.ts", `cache: "no-store",`, `cache: "force-cache",`);
edit("app/(console)/platform/page.tsx", '/readyz`, { cache: "no-store",', '/readyz`, { cache: "force-cache",');
// The theme comes from the browser (the switch already stores it client-side), not a cookie.
edit("app/layout.tsx", `(await cookies()).get("nx_theme")?.value`, `(undefined as string | undefined)`);
edit("app/(console)/layout.tsx", `(await cookies()).get("nx_theme")?.value`, `(undefined as string | undefined)`);
// Header chrome: say what this is, and no sign-out.
edit(
  "app/(console)/layout.tsx",
  `{session.kind === "public_demo" ? <>Public demo <span className="font-medium text-ink">read-only</span></>`,
  `{session.kind === "showcase" ? <>Static showcase <span className="font-medium text-ink">simulated</span></> : session.kind === "public_demo" ? <>Public demo <span className="font-medium text-ink">read-only</span></>`,
);
{
  const file = path.join(src, "app/(console)/layout.tsx");
  const text = fs.readFileSync(file, "utf8");
  const form = /\n\s*<form action=\{signOut\}>[\s\S]*?<\/form>/;
  if (!form.test(text)) die("app/(console)/layout.tsx: sign-out form not found");
  fs.writeFileSync(file, text.replace(form, ""));
}
edit(
  "app/(console)/layout.tsx",
  `import { requireSession } from "@/lib/admin";`,
  `import { requireSession } from "@/lib/admin";\nimport { ShowcaseBanner } from "@/showcase/banner";`,
);
edit(
  "app/(console)/layout.tsx",
  `lg:px-8 lg:py-7">\n          {children}`,
  `lg:px-8 lg:py-7">\n          <ShowcaseBanner capturedAt={process.env.SHOWCASE_CAPTURED_DATE ?? ""} decision={process.env.SHOWCASE_DECISION ?? null} />\n          {children}`,
);
// The tenant comes from the session (one tenant), not a request header.
edit("components/tenant-chrome.tsx", `(await headers()).get("x-nexus-path") ?? ""`, `""`);
// Query strings are not known at build time: filters show their defaults.
for (const [file, find] of [
  ["app/(console)/t/[tenant]/audit/page.tsx", "await searchParams"],
  ["app/(console)/t/[tenant]/decisions/page.tsx", "await searchParams"],
  ["app/(console)/t/[tenant]/page.tsx", "await searchParams"],
  ["app/(console)/t/[tenant]/usage/page.tsx", "await searchParams"],
]) {
  edit(file, find, "await (Promise.resolve({}) as typeof searchParams)");
}
// Pre-render every page the snapshot has data for.
const params = (fn) => `\nexport const dynamicParams = false;\nexport { ${fn} as generateStaticParams } from "@/showcase/params";\n`;
append("app/(console)/t/[tenant]/layout.tsx", params("tenantParams"));
append("app/(console)/t/[tenant]/decisions/[id]/page.tsx", params("decisionParams"));
append("app/(console)/t/[tenant]/routes/[...name]/page.tsx", params("routeParams"));
append("app/(console)/evaluations/[run]/page.tsx", params("runParams"));

fs.writeFileSync(
  path.join(work, "next.config.ts"),
  `import type { NextConfig } from "next";
const config: NextConfig = {
  output: "export",
  basePath: ${JSON.stringify(basePath)},
  trailingSlash: true,
  images: { unoptimized: true },
  poweredByHeader: false,
  devIndicators: false,
  reactStrictMode: true,
};
export default config;
`,
);

// ---- build ------------------------------------------------------------------------------------
function decisionForPlayground() {
  if (recording) return "";
  const snapshot = JSON.parse(fs.readFileSync(path.join(fixtures, "snapshot.json"), "utf8"));
  const list = snapshot[`/admin/v1/tenants/${meta.tenant}/decisions?limit=200`];
  return list ? (JSON.parse(list.body).decisions[0]?.request_id ?? "") : "";
}
const env = {
  ...process.env,
  SHOWCASE_MODE: recording ? "record" : "replay",
  SHOWCASE_FIXTURES: fixtures,
  SHOWCASE_NOW: meta.capturedAt,
  SHOWCASE_TENANT: meta.tenant,
  CONSOLE_PLAYGROUND_TENANT: meta.tenant, // the page shows the form; requests are simulated in the browser
  SHOWCASE_CAPTURED_DATE: meta.capturedAt.slice(0, 10),
  SHOWCASE_DECISION: decisionForPlayground(),
  NEXUS_ADMIN_URL: "http://127.0.0.1:8081",
  NEXT_TELEMETRY_DISABLED: "1",
  NODE_OPTIONS: `${process.env.NODE_OPTIONS ?? ""} --require ${JSON.stringify(path.join(here, "runtime.cjs"))}`.trim(),
};
const next = path.join(consoleDir, "node_modules", "next", "dist", "bin", "next");
const result = spawnSync(process.execPath, [next, "build"], { cwd: work, env, stdio: "inherit" });
if (result.status !== 0) die("next build failed");

// ---- snapshot ---------------------------------------------------------------------------------
if (recording) {
  const snapshot = {};
  for (const line of fs.readFileSync(path.join(fixtures, "recorded.jsonl"), "utf8").split("\n")) {
    if (!line) continue;
    const { path: key, status, body } = JSON.parse(line);
    snapshot[key] = { status, body: scrub(key, body) };
  }
  fs.rmSync(path.join(fixtures, "recorded.jsonl"));
  fs.writeFileSync(path.join(fixtures, "snapshot.json"), JSON.stringify(Object.fromEntries(Object.keys(snapshot).sort().map((k) => [k, snapshot[k]])), null, 1) + "\n");
  fs.writeFileSync(metaFile, JSON.stringify(meta, null, 2) + "\n");
  console.log(`showcase: recorded ${Object.keys(snapshot).length} responses; now build without --record`);
} else {
  const misses = path.join(fixtures, "misses.txt");
  if (fs.existsSync(misses)) die(`pages asked for data not in the snapshot:\n${fs.readFileSync(misses, "utf8")}`);
  flattenSegments(path.join(work, "out"));
  console.log(`showcase: static site in ${path.join(work, "out")} (base path ${basePath})`);
}

/** The export writes segment prefetch payloads as nested folders (__next.X/t/$d$tenant/page.txt),
 * but the client router requests them as one dot-joined file name (__next.X.t.$d$tenant.page.txt).
 * A static host cannot rewrite, so write each payload under the requested name as well. */
function flattenSegments(root) {
  let written = 0;
  const visit = (dir) => {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name);
      if (!entry.isDirectory()) continue;
      if (entry.name.startsWith("__next.")) {
        const walk = (sub, parts) => {
          for (const e of fs.readdirSync(sub, { withFileTypes: true })) {
            const p = path.join(sub, e.name);
            if (e.isDirectory()) walk(p, [...parts, e.name]);
            else {
              fs.copyFileSync(p, path.join(dir, [entry.name, ...parts, e.name].join(".")));
              written += 1;
            }
          }
        };
        walk(full, []);
      } else {
        visit(full);
      }
    }
  };
  visit(root);
  // Linux builds already write the flat names; Windows builds write nested folders. Either way,
  // every page needs its flat __PAGE__ payload or client navigation 404s.
  const pages = fs.readdirSync(root, { recursive: true }).filter((f) => String(f).endsWith("index.html")).length;
  const flat = fs
    .readdirSync(root, { recursive: true })
    .filter((f) => /^__next\.[^/\\]*__PAGE__\.txt$/.test(path.basename(String(f)))).length;
  if (flat < pages - 2) die(`only ${flat} flat segment payloads for ${pages} pages; the export layout changed`);
  console.log(`showcase: ${flat} segment payloads for ${pages} pages (${written} flattened here)`);
}

/** Only the synthetic tenant is kept; nothing secret-shaped survives. */
function scrub(key, body) {
  let data;
  try {
    data = JSON.parse(body);
  } catch {
    return body;
  }
  if (key.startsWith("/admin/v1/tenants?") && Array.isArray(data.tenants)) {
    data.tenants = data.tenants.filter((t) => t.id === meta.tenant);
  }
  const walk = (value) => {
    if (Array.isArray(value)) return value.map(walk);
    if (value && typeof value === "object") {
      return Object.fromEntries(
        Object.entries(value).map(([k, v]) => [k, /(^|_)(token|secret|password|pepper|api_key)$/i.test(k) ? "[removed]" : walk(v)]),
      );
    }
    return value;
  };
  return JSON.stringify(walk(data));
}
