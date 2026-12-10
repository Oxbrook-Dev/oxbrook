---
description: Allowed hosts, redirecting plain HTTP to HTTPS, HSTS and the other security headers, applied in Rust to every response.
---

# Security headers and hosts

`Security` names the hosts the app answers for, can send plain HTTP to HTTPS,
and adds the response headers browsers use to protect a site's users.

```python
from oxbrook import App, Security

app = App(security=Security(allowed_hosts=["api.example.com"]))
```

With only that, every response carries:

```
X-Content-Type-Options: nosniff
X-Frame-Options: DENY
Referrer-Policy: strict-origin-when-cross-origin
Cross-Origin-Opener-Policy: same-origin
Strict-Transport-Security: max-age=31536000      (over HTTPS only)
```

and a request for any other host is answered `400`.

Everything runs in Rust around routing, like [CORS](cors.md): the `404`, `405`,
`413` and `503` the server answers itself carry the headers too, as do static
files, and a request for a foreign host never reaches a worker.

## Options

| option | default | |
|---|---|---|
| `allowed_hosts` | `None` (any) | host names the app answers for; `*.example.com` for subdomains |
| `https_redirect` | `False` | answer plain HTTP with a `308` to HTTPS; needs `allowed_hosts` |
| `hsts_max_age` | `31536000` | seconds for `Strict-Transport-Security`; `None` to leave it out |
| `hsts_include_subdomains` | `False` | apply HSTS to every subdomain too |
| `hsts_preload` | `False` | ask to be on browsers' built-in HSTS list |
| `content_type_options` | `True` | `X-Content-Type-Options: nosniff` |
| `frame_options` | `"DENY"` | `X-Frame-Options`: `"DENY"`, `"SAMEORIGIN"` or `None` |
| `referrer_policy` | `"strict-origin-when-cross-origin"` | `Referrer-Policy` |
| `cross_origin_opener_policy` | `"same-origin"` | `Cross-Origin-Opener-Policy` |
| `content_security_policy` | `None` | `Content-Security-Policy`, as written |
| `permissions_policy` | `None` | `Permissions-Policy`, as written |
| `headers` | `{}` | any other headers, name to value |

Every value is checked when the app is built: an unknown referrer policy, a
header value with a line break, or a host with a scheme in it is an error at
startup, not a header a browser quietly ignores.

## Allowed hosts

```python
Security(allowed_hosts=["api.example.com", "*.example.com"])
```

The `Host` header (HTTP/2's `:authority`) is compared without its port and
without regard to case. `*.example.com` matches `eu.example.com` and
`a.b.example.com`, but not `example.com` itself, and never
`example.com.attacker.net`. An IPv6 address is written in brackets, `[::1]`.

A request for any other host, or with no host at all, is answered `400` with
problem details and goes no further: no handler, middleware or static mount
sees it. That closes two attacks:

- **A forged `Host`.** Code that builds an absolute URL from the request — a
  password-reset link in an email, a redirect, a cached page — would build it
  for whatever domain the client named.
- **DNS rebinding.** A malicious page points its own domain at `127.0.0.1` or
  a private address, and the browser then talks to an app that was never meant
  to be reachable from the internet, with the attacker's name in `Host`.

Health probes (`/livez`, `/readyz`) are answered before the check: an
orchestrator calls a pod by its address, which is not one of the app's names.

## Redirecting to HTTPS

```python
Security(allowed_hosts=["api.example.com"], https_redirect=True)
```

A request over plain HTTP is answered `308 Permanent Redirect` to the same
path and query over HTTPS, on the default port. `308` keeps the method and the
body, so a `POST` stays a `POST`. Probes are not redirected.

`https_redirect` needs `allowed_hosts`: the redirect is built from the
request's `Host`, and without a list the client chooses where it is sent.

### Behind a proxy

When a load balancer or proxy terminates TLS, every request reaches the app as
plain HTTP. The proxy says what the client used in `X-Forwarded-Proto`, and
the app believes it only from a proxy it trusts:

```python
app = App(
    trusted_proxies=["10.0.0.0/8"],
    security=Security(allowed_hosts=["api.example.com"], https_redirect=True),
)
```

Without `trusted_proxies`, `X-Forwarded-Proto` is ignored, since anyone can
send it, and every request would be redirected to HTTPS again forever. Only
the last value counts, the one the nearest proxy wrote. Many platforms
redirect to HTTPS at the proxy already; there, leave `https_redirect` off.

## HSTS

`Strict-Transport-Security` tells a browser to use HTTPS alone for the host
from then on, for `hsts_max_age` seconds, so a network attacker cannot hold a
user on plain HTTP. It is sent only on responses to requests that arrived over
HTTPS, directly or through a trusted proxy: browsers ignore it over plain
HTTP, where it could be stripped anyway.

A browser keeps the rule for the whole period. On a domain that has served
plain HTTP, start low and raise it once everything works over HTTPS:

```python
Security(hsts_max_age=300)          # five minutes, while checking
Security(hsts_max_age=63_072_000)   # two years, once settled
```

`hsts_include_subdomains=True` extends it to every subdomain, including ones
other teams run. `hsts_preload=True` adds `preload`, for submitting the
domain to the list browsers ship with; it requires both of the others and a
year or more, and is hard to undo.

## Content Security Policy

There is no default `content_security_policy`. A policy describes the pages it
protects, and a wrong one breaks them; an API that serves only JSON gains
little from one. For an app that serves pages:

```python
Security(content_security_policy="default-src 'self'; frame-ancestors 'none'")
```

The bundled Swagger UI at `/docs` loads its scripts and styles from a CDN, so
a strict policy blocks it. A route keeps any header it sets itself, which is
how one page gets a looser policy than the rest:

```python
@app.get("/report")
async def report(_: Request):
    return Response(html, content_type="text/html",
                    headers={"content-security-policy": "default-src 'self' cdn.example.com"})
```

## Turning headers off

Set any of them to `None` (`content_type_options` to `False`) to leave it out,
for instance when a proxy in front adds its own. `headers` adds any header
there is no option for:

```python
Security(frame_options=None, headers={"X-Robots-Tag": "noindex"})
```
