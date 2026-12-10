#!/usr/bin/env python3
"""Security: allowed hosts, the HTTPS redirect, and security headers.

All three run in Rust around routing, so the suite checks them on responses no
handler produced (a 404, a 405, a 413, a Rust 422, a static file, a CORS
preflight) as well as on a handler's, over plain HTTP, over TLS on HTTP/1.1
and HTTP/2, and behind a proxy that does or does not have the right to say
the client used HTTPS.

The defects this guards against are the ones each feature exists for: a forged
`Host` reaching the app (cache poisoning, links and password-reset mails built
for an attacker's domain, DNS rebinding into a private network); a redirect
whose target the client chooses; HSTS sent over plain HTTP, or believed from a
header anyone can send; and a policy header overwriting one a route set on
purpose.
"""
import socket
import sys
import tempfile
from pathlib import Path

import _certs
import httpx
from oxbrook import CORS, App, Health, Request, Response, Security
from oxbrook.testing import TestClient

failures: list[str] = []


def check(cond: bool, msg: str) -> None:
    if not cond:
        failures.append(msg)


DEFAULTS = {
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "strict-origin-when-cross-origin",
    "cross-origin-opener-policy": "same-origin",
}


def has_defaults(response: httpx.Response, where: str) -> None:
    for name, value in DEFAULTS.items():
        check(response.headers.get(name) == value,
              f"{where}: {name} was {response.headers.get(name)!r}, expected {value!r}")


def build(**security) -> App:
    app = App(security=Security(**security), cors=CORS(allow_origins=["https://site.example"]),
              health=Health())

    @app.get("/")
    async def index(_: Request):
        return {"ok": True}

    @app.get("/items/{item_id}")
    async def item(_: Request, item_id: int):
        return {"id": item_id}

    @app.post("/echo")
    async def echo(request: Request):
        return {"size": len(await request.read())}

    @app.get("/framed")
    async def framed(_: Request):
        # A route that sets its own policy keeps it.
        return Response(b"<p>ok</p>", content_type="text/html",
                        headers={"x-frame-options": "SAMEORIGIN",
                                 "content-security-policy": "default-src 'self'"})

    static = Path(tempfile.mkdtemp(prefix="oxbrook-security-"))
    (static / "a.txt").write_text("static")
    app.static("/files", static)
    return app


def raw(port: int, request: bytes) -> bytes:
    """One request over a bare socket, for what httpx will not send."""
    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        s.sendall(request)
        chunks = []
        while True:
            try:
                chunk = s.recv(65536)
            except TimeoutError:
                break
            if not chunk:
                break
            chunks.append(chunk)
            if b"\r\n\r\n" in b"".join(chunks):
                break
        return b"".join(chunks)


def headers_on_every_response() -> None:
    app = build()
    with TestClient(app, max_body=1024) as c:
        has_defaults(c.get("/"), "a handler's response")
        has_defaults(c.get("/nowhere"), "Rust's 404")
        has_defaults(c.post("/"), "Rust's 405")
        has_defaults(c.get("/items/abc"), "Rust's 422")
        has_defaults(c.post("/echo", content=b"x" * 4096), "Rust's 413")
        has_defaults(c.get("/files/a.txt"), "a static file")
        preflight = c.request("OPTIONS", "/", headers={
            "origin": "https://site.example", "access-control-request-method": "GET"})
        check(preflight.status_code == 204, f"preflight answered {preflight.status_code}")
        has_defaults(preflight, "a CORS preflight")

        framed = c.get("/framed")
        check(framed.headers.get("x-frame-options") == "SAMEORIGIN",
              f"the policy overwrote a route's own X-Frame-Options: "
              f"{framed.headers.get('x-frame-options')!r}")
        check(framed.headers.get_list("x-frame-options") == ["SAMEORIGIN"],
              "X-Frame-Options was sent twice")
        check(framed.headers.get("content-security-policy") == "default-src 'self'",
              "a route's own CSP was replaced")

        # Plain HTTP from a peer that is not a trusted proxy: no HSTS, even if
        # the request claims to have been HTTPS.
        check("strict-transport-security" not in c.get("/").headers,
              "HSTS was sent over plain HTTP")
        claimed = c.get("/", headers={"x-forwarded-proto": "https"})
        check("strict-transport-security" not in claimed.headers,
              "HSTS was sent because an untrusted client said it used HTTPS")


def hsts_over_tls() -> None:
    certs = Path(tempfile.mkdtemp(prefix="oxbrook-security-tls-"))
    cert, key = _certs.issue(certs, "security")
    app = build(hsts_max_age=600, hsts_include_subdomains=True)
    with TestClient(app, tls_cert=cert, tls_key=key) as c:
        r = c.get("/")
        check(r.headers.get("strict-transport-security") == "max-age=600; includeSubDomains",
              f"HSTS over TLS was {r.headers.get('strict-transport-security')!r}")
        has_defaults(r, "a response over TLS")
        check("strict-transport-security" in c.get("/nowhere").headers,
              "HSTS missing from Rust's 404 over TLS")
        with httpx.Client(http2=True, verify=c._trust, base_url=c.base_url) as h2:
            r = h2.get("/")
            check(r.http_version == "HTTP/2", f"expected HTTP/2, got {r.http_version}")
            check("strict-transport-security" in r.headers, "HSTS missing over HTTP/2")

    # Preload is spelled the way the preload list requires.
    app = build(hsts_max_age=63072000, hsts_include_subdomains=True, hsts_preload=True)
    with TestClient(app, tls_cert=cert, tls_key=key) as c:
        value = c.get("/").headers.get("strict-transport-security")
        check(value == "max-age=63072000; includeSubDomains; preload",
              f"preload HSTS was {value!r}")

    # None turns it off.
    with TestClient(build(hsts_max_age=None), tls_cert=cert, tls_key=key) as c:
        check("strict-transport-security" not in c.get("/").headers,
              "hsts_max_age=None still sent HSTS")


def behind_a_proxy() -> None:
    app = build(allowed_hosts=["api.example.com"], https_redirect=True)
    trusted = App(security=Security(allowed_hosts=["api.example.com"], https_redirect=True),
                  trusted_proxies=["127.0.0.1"])

    @trusted.get("/")
    async def index(_: Request):
        return {"ok": True}

    host = {"host": "api.example.com"}
    with TestClient(trusted) as c:
        r = c.get("/", headers={**host, "x-forwarded-proto": "https"}, follow_redirects=False)
        check(r.status_code == 200,
              f"a trusted proxy's X-Forwarded-Proto: https was not believed: {r.status_code}")
        check(r.headers.get("strict-transport-security") == "max-age=31536000",
              f"HSTS behind a trusted TLS proxy was {r.headers.get('strict-transport-security')!r}")
        r = c.get("/", headers={**host, "x-forwarded-proto": "http"}, follow_redirects=False)
        check(r.status_code == 308, f"plain HTTP through the proxy answered {r.status_code}")
        # Only the nearest proxy's word counts: a client's own `https` followed
        # by the proxy's `http` is plain HTTP.
        r = c.get("/", headers={**host, "x-forwarded-proto": "https, http"},
                  follow_redirects=False)
        check(r.status_code == 308, "an earlier X-Forwarded-Proto entry was believed")

    # The same header from a peer that is not a trusted proxy is ignored.
    with TestClient(app) as c:
        r = c.get("/", headers={**host, "x-forwarded-proto": "https"}, follow_redirects=False)
        check(r.status_code == 308,
              f"an untrusted X-Forwarded-Proto skipped the redirect: {r.status_code}")


def allowed_hosts() -> None:
    app = build(allowed_hosts=["api.example.com", "*.example.org", "127.0.0.1"])
    with TestClient(app) as c:
        check(c.get("/").status_code == 200, "the test client's own host was refused")
        for name in ("api.example.com", "API.EXAMPLE.COM", "api.example.com:8443",
                     "a.example.org", "a.b.example.org"):
            r = c.get("/", headers={"host": name})
            check(r.status_code == 200, f"allowed host {name!r} answered {r.status_code}")
        for name in ("evil.example", "example.org", "badexample.org", "api.example.com.evil.net",
                     "user@api.example.com", "[::1]"):
            r = c.get("/", headers={"host": name})
            check(r.status_code == 400, f"host {name!r} answered {r.status_code}, expected 400")
            if r.status_code == 400:
                check(r.headers.get("content-type") == "application/problem+json",
                      "a refused host was not answered with problem details")
                check(r.json().get("detail") == "unknown host",
                      f"refused host body was {r.text!r}")
                has_defaults(r, "a refused host")
        # Nothing was routed for a refused host, so nothing a handler or a
        # static mount could leak was reached.
        check(c.get("/files/a.txt", headers={"host": "evil.example"}).status_code == 400,
              "a static file was served for a foreign host")
        # Probes answer whatever the host: an orchestrator calls a pod by IP.
        r = c.get("/livez", headers={"host": "10.1.2.3:8000"})
        check(r.status_code == 200, f"/livez for a pod address answered {r.status_code}")

        # A request with no Host at all names nothing that can be checked.
        answer = raw(c.port, b"GET / HTTP/1.0\r\n\r\n")
        check(answer.startswith(b"HTTP/1.0 400") or answer.startswith(b"HTTP/1.1 400"),
              f"a request with no Host answered {answer[:20]!r}")
        # A WebSocket upgrade for a foreign host is refused before the handshake.
        answer = raw(c.port, b"GET / HTTP/1.1\r\nHost: evil.example\r\nUpgrade: websocket\r\n"
                             b"Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
                             b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n")
        check(answer.startswith(b"HTTP/1.1 400"),
              f"an upgrade for a foreign host answered {answer[:20]!r}")

    # HTTP/2 carries the host in :authority, and is checked the same way.
    certs = Path(tempfile.mkdtemp(prefix="oxbrook-security-h2-"))
    cert, key = _certs.issue(certs, "hosts")
    app = build(allowed_hosts=["127.0.0.1"])
    with TestClient(app, tls_cert=cert, tls_key=key) as c:
        with httpx.Client(http2=True, verify=c._trust, base_url=c.base_url) as h2:
            r = h2.get("/")
            check(r.http_version == "HTTP/2" and r.status_code == 200,
                  f"HTTP/2 to an allowed host: {r.http_version} {r.status_code}")
            r = h2.get("/", headers={"host": "evil.example"})
            check(r.status_code == 400, f"HTTP/2 with a foreign :authority answered "
                                        f"{r.status_code}")


def https_redirect() -> None:
    app = build(allowed_hosts=["api.example.com", "127.0.0.1"], https_redirect=True)
    with TestClient(app) as c:
        r = c.get("/items/7?full=1", headers={"host": "api.example.com:8080"},
                  follow_redirects=False)
        check(r.status_code == 308, f"plain HTTP answered {r.status_code}, expected 308")
        check(r.headers.get("location") == "https://api.example.com/items/7?full=1",
              f"redirect went to {r.headers.get('location')!r}")
        r = c.post("/echo", content=b"payload", headers={"host": "api.example.com"},
                   follow_redirects=False)
        check(r.status_code == 308, f"a POST answered {r.status_code}; 308 keeps the method")
        # A foreign host is refused, never redirected to.
        r = c.get("/", headers={"host": "evil.example"}, follow_redirects=False)
        check(r.status_code == 400 and "location" not in r.headers,
              f"a foreign host was redirected: {r.status_code} {r.headers.get('location')!r}")
        # Probes are not redirected either.
        check(c.get("/livez", follow_redirects=False).status_code == 200,
              "a probe was redirected")

    certs = Path(tempfile.mkdtemp(prefix="oxbrook-security-redirect-"))
    cert, key = _certs.issue(certs, "redirect")
    with TestClient(app, tls_cert=cert, tls_key=key) as c:
        r = c.get("/", follow_redirects=False)
        check(r.status_code == 200, f"a request already over TLS answered {r.status_code}")


def refusals() -> None:
    def refused(kind: type, fragment: str, **options) -> None:
        try:
            Security(**options)
        except kind as exc:
            check(fragment in str(exc), f"{options}: message {exc!r} lacks {fragment!r}")
            return
        failures.append(f"Security({options}) was accepted")

    refused(ValueError, "needs allowed_hosts", https_redirect=True)
    refused(ValueError, "needs allowed_hosts", https_redirect=True, allowed_hosts=["*"])
    refused(TypeError, "not a single string", allowed_hosts="api.example.com")
    refused(ValueError, "empty", allowed_hosts=[])
    for bad in ("https://api.example.com", "api.example.com:443", "api.example.com/x",
                "*.com", "a*.example.com", "exa mple.com", "-bad.example.com", ""):
        refused(ValueError, "host name", allowed_hosts=[bad])
    refused(ValueError, "hsts_include_subdomains=True", hsts_preload=True)
    refused(ValueError, "a year", hsts_preload=True, hsts_include_subdomains=True,
            hsts_max_age=600)
    refused(ValueError, "need hsts_max_age", hsts_max_age=None, hsts_include_subdomains=True)
    refused(ValueError, "seconds", hsts_max_age=-1)
    refused(ValueError, "seconds", hsts_max_age=True)
    refused(ValueError, "DENY", frame_options="ALLOW-FROM https://x")
    refused(ValueError, "referrer_policy", referrer_policy="nope")
    refused(ValueError, "cross_origin_opener_policy", cross_origin_opener_policy="nope")
    refused(ValueError, "single-line", content_security_policy="default-src\r\nx: y")
    refused(ValueError, "frame_options=", headers={"X-Frame-Options": "DENY"})
    refused(ValueError, "hsts_max_age=", headers={"Strict-Transport-Security": "max-age=1"})
    refused(ValueError, "not a valid HTTP header name", headers={"bad header": "x"})
    refused(ValueError, "single-line", headers={"x-custom": "a\nb"})
    try:
        App(security="strict")
        failures.append("App(security='strict') was accepted")
    except TypeError:
        pass

    # What is accepted is normalised.
    s = Security(allowed_hosts=["API.Example.com", "*.example.org", "[::1]"],
                 frame_options="sameorigin", headers={"X-Custom": "1"})
    check(s.allowed_hosts == ("api.example.com", ".example.org", "[::1]"),
          f"hosts normalised to {s.allowed_hosts}")
    check(("x-frame-options", "SAMEORIGIN") in s.response_headers(),
          "frame_options was not upper-cased")
    check(("x-custom", "1") in s.response_headers(), "extra headers were dropped")
    check(Security(allowed_hosts=["*"]).as_spec()[0] == [], "'*' should mean any host")


def extra_headers_and_none() -> None:
    app = build(frame_options=None, referrer_policy=None, cross_origin_opener_policy=None,
                content_type_options=False, permissions_policy="camera=()",
                content_security_policy="default-src 'none'",
                headers={"X-Robots-Tag": "noindex"})
    with TestClient(app) as c:
        r = c.get("/")
        for name in DEFAULTS:
            check(name not in r.headers, f"{name} was sent though turned off")
        check(r.headers.get("permissions-policy") == "camera=()", "permissions_policy missing")
        check(r.headers.get("content-security-policy") == "default-src 'none'",
              "content_security_policy missing")
        check(r.headers.get("x-robots-tag") == "noindex", "an extra header was not sent")

    # Without a policy nothing is added.
    plain = App()

    @plain.get("/")
    async def index(_: Request):
        return {}

    with TestClient(plain) as c:
        r = c.get("/")
        check(not any(name in r.headers for name in DEFAULTS),
              "security headers were sent by an app that asked for none")
        check(c.get("/", headers={"host": "anything.example"}).status_code == 200,
              "an app with no allowed_hosts refused a host")


def main() -> None:
    for step in (headers_on_every_response, hsts_over_tls, behind_a_proxy, allowed_hosts,
                 https_redirect, refusals, extra_headers_and_none):
        try:
            step()
            print(f"  {step.__name__}: ok")
        except Exception as exc:
            failures.append(f"{step.__name__} raised {type(exc).__name__}: {exc}")
            print(f"  {step.__name__}: ERROR")

    if failures:
        print("\nfailures:")
        for f in failures:
            print(f"  - {f}")
    print("\nRESULT:", "FAIL" if failures else "PASS")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
