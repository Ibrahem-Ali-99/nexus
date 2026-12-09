import { NextResponse, type NextRequest } from "next/server";
import { allowPageView, publicDemo } from "./lib/demo";

/** A fresh nonce per request: scripts run only with the nonce (no inline or third-party
 * scripts). Styles allow inline attributes, which React components use for sizes. */
export function proxy(request: NextRequest) {
  const nonce = Buffer.from(crypto.randomUUID()).toString("base64");
  const dev = process.env.NODE_ENV === "development";
  const csp = [
    "default-src 'self'",
    `script-src 'self' 'nonce-${nonce}' 'strict-dynamic'${dev ? " 'unsafe-eval'" : ""}`,
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data:",
    "font-src 'self'",
    "connect-src 'self'",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",
  ].join("; ");
  if (
    publicDemo() &&
    !allowPageView(request.nextUrl.pathname, request.headers)
  ) {
    return new NextResponse("Too many requests: try again in a minute.", {
      status: 429,
      headers: {
        "retry-after": "60",
        "content-type": "text/plain; charset=utf-8",
        "Content-Security-Policy": csp,
      },
    });
  }
  const headers = new Headers(request.headers);
  headers.set("x-nonce", nonce);
  headers.set("x-nexus-path", request.nextUrl.pathname); // lets layouts know the tenant in the URL
  headers.set("Content-Security-Policy", csp);
  const response = NextResponse.next({ request: { headers } });
  response.headers.set("Content-Security-Policy", csp);
  return response;
}

export const config = {
  matcher: [{ source: "/((?!_next/static|_next/image|favicon.ico).*)" }],
};
