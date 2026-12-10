// Serves the static showcase export the way GitHub Pages does: files live under basePath /nexus.
import http from "node:http";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const root = path.join(here, "..", ".showcase", "out");
const base = process.env.SHOWCASE_BASE_PATH ?? "/nexus";
const port = Number(process.env.PORT ?? 4321);

function fileFor(urlPath) {
  let p = urlPath;
  if (base && p.startsWith(base)) p = p.slice(base.length) || "/";
  if (p.endsWith("/")) p += "index.html";
  const file = path.join(root, p.replace(/^\//, "").replace(/\//g, path.sep));
  if (!file.startsWith(root)) return null;
  return file;
}

const server = http.createServer((req, res) => {
  const url = new URL(req.url ?? "/", `http://127.0.0.1:${port}`);
  const file = fileFor(url.pathname);
  if (!file || !fs.existsSync(file) || fs.statSync(file).isDirectory()) {
    const fallback = path.join(root, "404.html");
    res.writeHead(404, { "content-type": "text/html; charset=utf-8" });
    res.end(fs.readFileSync(fs.existsSync(fallback) ? fallback : path.join(root, "index.html")));
    return;
  }
  const ext = path.extname(file);
  const type =
    ext === ".html"
      ? "text/html; charset=utf-8"
      : ext === ".js"
        ? "text/javascript; charset=utf-8"
        : ext === ".css"
          ? "text/css; charset=utf-8"
          : ext === ".json"
            ? "application/json"
            : ext === ".woff2"
              ? "font/woff2"
              : "application/octet-stream";
  res.writeHead(200, { "content-type": type });
  fs.createReadStream(file).pipe(res);
});

server.listen(port, () => {
  console.log(`showcase preview: http://127.0.0.1:${port}${base}/`);
});