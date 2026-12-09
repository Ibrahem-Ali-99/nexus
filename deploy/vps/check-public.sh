#!/usr/bin/env bash
# Public exposure check:   deploy/vps/check-public.sh https://demo.example.com
# Fails (exit 1) unless the demo answers and every internal surface is refused. Run after each
# deploy, from the health timer, and from a machine outside the VPS to test the firewall:
#   CHECK_PORTS=1 deploy/vps/check-public.sh https://demo.example.com
# CURL_OPTS=-k allows a local rehearsal with Caddy's internal certificate.
set -uo pipefail

base="${1:?usage: check-public.sh <https://host>}"
base="${base%/}"
failed=0
code() { curl -s ${CURL_OPTS:-} -o /dev/null -m 10 -w '%{http_code}' "$@"; }
expect() {
  local want="$1" what="$2"; shift 2
  local got
  got="$(code "$@")"
  if [[ "$got" == "$want" ]]; then echo "ok    $what ($got)"; else echo "FAIL  $what: expected $want, got $got"; failed=1; fi
}

expect 200 "demo entry page"                 "$base/login"
# Refused by the proxy itself: a 404 with an empty body. (The console's own not-found page is
# also a 404, but has a body; it must not be what answers these paths.)
refused() {
  local what="$1"; shift
  local got
  got="$(curl -s ${CURL_OPTS:-} -o /dev/null -m 10 -w '%{http_code}:%{size_download}' "$@")"
  if [[ "$got" == "404:0" ]]; then echo "ok    $what (refused at the proxy)"; else echo "FAIL  $what: expected 404:0 from the proxy, got $got"; failed=1; fi
}
refused "gateway API not public"   -X POST "$base/v1/chat/completions"
refused "model list not public"    "$base/v1/models"
refused "admin API not routed"     "$base/admin/v1/whoami"
refused "metrics not routed"       "$base/metrics"
refused "readiness not routed"     "$base/readyz"
refused "Grafana not routed"       "$base/grafana/"
refused "Prometheus not routed"    "$base/prometheus/graph"
# Well over the 16 KB cap: a smaller excess can be answered by the console's own refusal
# (no session) before the proxy reads past the cap; any body the console reads is cut at 16 KB.
expect 413 "oversized body refused"          -X POST -H 'content-type: application/json' --data-binary "@-" "$base/api/playground" < <(head -c 200000 /dev/zero | tr '\0' 'a')
expect 401 "playground needs a demo session" -X POST -H "origin: $base" -H 'content-type: application/json' -d '{}' "$base/api/playground"

headers="$(curl -s ${CURL_OPTS:-} -D - -o /dev/null -m 10 "$base/login")"
for h in strict-transport-security x-frame-options content-security-policy x-content-type-options; do
  if grep -qi "^$h:" <<<"$headers"; then echo "ok    header $h"; else echo "FAIL  header $h missing"; failed=1; fi
done
if grep -qi '^server:' <<<"$headers"; then echo "FAIL  Server header present"; failed=1; else echo "ok    no Server header"; fi

if [[ "${CHECK_PORTS:-}" == "1" ]]; then
  host="$(sed -E 's#^https?://([^/:]+).*#\1#' <<<"$base")"
  for port in 3000 3100 3200 4317 4318 5432 6379 6432 8080 8081 9090 9100; do
    if timeout 3 bash -c "</dev/tcp/$host/$port" 2>/dev/null; then echo "FAIL  port $port reachable"; failed=1; else echo "ok    port $port closed"; fi
  done
fi
# Positive check: an anonymous visitor can open the demo and read its data. CHECK_SESSION=0
# skips it (e.g. before the first demo-reset has seeded the tenant).
if [[ "${CHECK_SESSION:-1}" == 1 ]]; then
  insecure=""; if [[ "${CURL_OPTS:-}" == *-k* ]]; then insecure="--insecure"; fi
  python3 "$(dirname "$0")/check-demo-session.py" "$base" $insecure || failed=1
fi
exit "$failed"
