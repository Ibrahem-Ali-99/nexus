"""Positive demo check: open an anonymous demo session and read the demo tenant's overview.

Standard library only (runs on the VPS host). Exits 1 if the session cannot be opened or the
page cannot load its data, which is what a failed reset (revoked viewer credential) looks like.
Usage: python3 check-demo-session.py https://demo.example.com [--insecure]
"""

import ssl
import sys
import urllib.error
import urllib.request
import uuid
from html.parser import HTMLParser


class Forms(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.forms: list[dict[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: v or "" for k, v in attrs}
        if tag == "form":
            self.forms.append({})
        elif tag == "input" and self.forms and a.get("name"):
            self.forms[-1][a["name"]] = a.get("value", "")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


def main() -> int:
    base = sys.argv[1].rstrip("/")
    if not base.startswith("https://"):
        print("FAIL  the base URL must be https://")
        return 1
    ctx = ssl.create_default_context()
    if "--insecure" in sys.argv:  # local rehearsal with Caddy's internal CA only
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx), NoRedirect)
    parser = Forms()
    parser.feed(opener.open(f"{base}/login", timeout=15).read().decode())
    entry = next((f for f in parser.forms if any(k.startswith("$ACTION") for k in f)), None)
    if entry is None:
        print("FAIL  no demo entry form on /login")
        return 1
    boundary = uuid.uuid4().hex
    body = (
        "".join(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'
            for k, v in entry.items()
        )
        + f"--{boundary}--\r\n"
    )
    request = urllib.request.Request(  # noqa: S310 - https only, checked above
        f"{base}/login",
        data=body.encode(),
        headers={"content-type": f"multipart/form-data; boundary={boundary}", "origin": base},
    )
    try:
        opener.open(request, timeout=30)
        print("FAIL  starting a demo session did not redirect")
        return 1
    except urllib.error.HTTPError as redirect:
        cookie = next(
            (
                c.split(";")[0]
                for c in redirect.headers.get_all("set-cookie") or []
                if c.startswith("nx_session=")
            ),
            None,
        )
        location = redirect.headers.get("location", "")
    if not cookie or not location.startswith("/t/"):
        print("FAIL  no demo session issued (is the viewer credential valid?)")
        return 1
    page = (
        opener.open(
            urllib.request.Request(f"{base}{location}", headers={"cookie": cookie}),  # noqa: S310
            timeout=30,
        )
        .read()
        .decode()
    )
    if "Could not load" in page or "not allowed to read this" in page:
        print("FAIL  the demo session opened but its data does not load")
        return 1
    print("ok    anonymous demo session opens and reads the demo tenant")
    return 0


if __name__ == "__main__":
    sys.exit(main())
