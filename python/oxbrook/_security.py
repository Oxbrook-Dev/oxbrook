"""Allowed hosts, the HTTPS redirect, and security headers.

    app = App(security=Security(allowed_hosts=["api.example.com"]))

Applied in Rust around routing, to every response the server sends, including
the ones it answers without waking a worker. Every value is checked here, when
the app is built, so a typo is an error at startup rather than a header a
browser silently ignores.
"""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

#: RFC 9110 token characters: what a header name may be made of.
_TOKEN = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
_LABEL = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?")

_REFERRER = frozenset({
    "no-referrer", "no-referrer-when-downgrade", "origin", "origin-when-cross-origin",
    "same-origin", "strict-origin", "strict-origin-when-cross-origin", "unsafe-url",
})
_OPENER = frozenset({"same-origin", "same-origin-allow-popups", "noopener-allow-popups",
                     "unsafe-none"})
_FRAMES = frozenset({"DENY", "SAMEORIGIN"})

#: Headers with an option of their own, so `headers=` cannot set them twice.
_OWNED = {
    "strict-transport-security": "hsts_max_age",
    "x-content-type-options": "content_type_options",
    "x-frame-options": "frame_options",
    "referrer-policy": "referrer_policy",
    "cross-origin-opener-policy": "cross_origin_opener_policy",
    "content-security-policy": "content_security_policy",
    "permissions-policy": "permissions_policy",
}

#: What browsers require of a domain before adding it to the HSTS preload list.
_PRELOAD_MIN_AGE = 31_536_000


def _value(name: str, value: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string, got {type(value).__name__}")
    if not value or any(c in value for c in "\r\n\0"):
        raise ValueError(f"{name} must be a non-empty single-line value")
    return value


def check_host(value: str) -> str:
    """One entry of `allowed_hosts`, as the server matches it: a lowercase
    host, `.suffix` for `*.suffix`, or `*` for any."""
    if not isinstance(value, str):
        raise TypeError(f"allowed host {value!r} must be a string")
    host = value.strip().lower()
    if host == "*":
        return host
    wild = host.startswith("*.")
    name = host[2:] if wild else host
    if host.startswith("[") and host.endswith("]") and not wild:
        return host  # an IPv6 literal, matched as written
    labels = name.split(".")
    if ("://" in host or "/" in host or ":" in name or "*" in name
            or not all(_LABEL.fullmatch(label) for label in labels)
            or (wild and len(labels) < 2)):
        raise ValueError(
            f"allowed host {value!r} must be a host name with no scheme, port or path, "
            f"like 'api.example.com'; '*.example.com' for its subdomains; an IPv6 "
            f"address in brackets; or '*' for any"
        )
    return "." + name if wild else name


@dataclass(frozen=True, slots=True)
class Security:
    """Which hosts the app answers for, whether plain HTTP is sent to HTTPS,
    and the security headers every response carries.

    `allowed_hosts` lists the names clients may reach the app by, matched
    against the `Host` header (or HTTP/2's `:authority`) without its port.
    `"*.example.com"` matches any subdomain of `example.com`, at any depth,
    but not `example.com` itself. A request for any other host is answered
    `400` before routing. Left as None, any host is served. Setting it stops
    a forged `Host` from reaching code that builds links or redirects from
    it, and stops DNS rebinding from turning a browser into a client of an
    app on a private network. Health probes are answered before the check,
    since an orchestrator calls a pod by its address.

    `https_redirect` answers a plain-HTTP request with a `308` to the same
    path over HTTPS, on the default port. Behind a proxy that terminates TLS,
    the request is HTTPS when a trusted proxy (`trusted_proxies`) says so in
    `X-Forwarded-Proto`; without one every request looks like plain HTTP and
    would be redirected forever. It needs `allowed_hosts`, because the
    redirect is built from the request's `Host`, which a client chooses.

    `hsts_max_age` sends `Strict-Transport-Security` for that many seconds on
    responses to HTTPS requests, telling the browser to use HTTPS alone for
    the host from then on. It is never sent over plain HTTP, where browsers
    ignore it. Start low (`300`) when turning it on for a domain that has
    served plain HTTP, since browsers keep the rule for the whole period.
    `hsts_include_subdomains` extends it to every subdomain; `hsts_preload`
    asks to be on browsers' built-in list, which needs both of the above and
    a year or more.

    The rest set one header each, and None leaves it out:

    * `content_type_options`: `X-Content-Type-Options: nosniff`, so a browser
      never runs a response as a script or style its content type does not say.
    * `frame_options`: `X-Frame-Options`, `"DENY"` or `"SAMEORIGIN"`, against
      clickjacking.
    * `referrer_policy`: how much of the URL a browser passes on in `Referer`.
    * `cross_origin_opener_policy`: isolates the page's window from ones that
      other origins open.
    * `content_security_policy` and `permissions_policy`: written as given.
      No default: a policy is specific to the pages it protects, and a wrong
      one breaks them, including the bundled Swagger UI at `/docs`.

    `headers` adds any others, as a mapping of name to value.

    A header the handler already set is left alone, so one route can carry a
    looser policy than the rest.
    """

    allowed_hosts: Iterable[str] | None = None
    https_redirect: bool = False
    hsts_max_age: int | None = 31_536_000
    hsts_include_subdomains: bool = False
    hsts_preload: bool = False
    content_type_options: bool = True
    frame_options: str | None = "DENY"
    referrer_policy: str | None = "strict-origin-when-cross-origin"
    cross_origin_opener_policy: str | None = "same-origin"
    content_security_policy: str | None = None
    permissions_policy: str | None = None
    headers: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        hosts = self.allowed_hosts
        if hosts is not None:
            if isinstance(hosts, str):
                raise TypeError("allowed_hosts is a list of hosts, not a single string")
            hosts = tuple(check_host(h) for h in hosts)
            if not hosts:
                raise ValueError("allowed_hosts is empty; list at least one host, or "
                                 "leave it None to serve any")
            object.__setattr__(self, "allowed_hosts", hosts)
        if self.https_redirect and (hosts is None or "*" in hosts):
            raise ValueError(
                "https_redirect needs allowed_hosts: the redirect is built from the "
                "request's Host header, and without a list a client chooses where "
                "it is sent"
            )
        age = self.hsts_max_age
        if age is not None and (isinstance(age, bool) or not isinstance(age, int) or age < 0):
            raise ValueError("hsts_max_age is a number of seconds, or None")
        if (self.hsts_include_subdomains or self.hsts_preload) and age is None:
            raise ValueError("hsts_include_subdomains and hsts_preload need hsts_max_age")
        if self.hsts_preload and (not self.hsts_include_subdomains or age < _PRELOAD_MIN_AGE):
            raise ValueError(
                "hsts_preload needs hsts_include_subdomains=True and an hsts_max_age of "
                f"at least {_PRELOAD_MIN_AGE} (a year): browsers refuse the list otherwise"
            )
        if self.frame_options is not None:
            frame = _value("frame_options", self.frame_options).upper()
            if frame not in _FRAMES:
                raise ValueError("frame_options is 'DENY', 'SAMEORIGIN' or None")
            object.__setattr__(self, "frame_options", frame)
        if self.referrer_policy is not None and self.referrer_policy not in _REFERRER:
            raise ValueError(f"referrer_policy must be one of {sorted(_REFERRER)}, or None")
        opener = self.cross_origin_opener_policy
        if opener is not None and opener not in _OPENER:
            raise ValueError(f"cross_origin_opener_policy must be one of {sorted(_OPENER)}, "
                             f"or None")
        for name in ("content_security_policy", "permissions_policy"):
            if getattr(self, name) is not None:
                _value(name, getattr(self, name))
        extra = {}
        for name, value in dict(self.headers).items():
            if not isinstance(name, str) or not _TOKEN.fullmatch(name):
                raise ValueError(f"header name {name!r} is not a valid HTTP header name")
            owner = _OWNED.get(name.lower())
            if owner is not None:
                raise ValueError(f"set {name} with {owner}=, not headers=")
            extra[name.lower()] = _value(f"header {name}", value)
        object.__setattr__(self, "headers", extra)

    def response_headers(self) -> list[tuple[str, str]]:
        """Every header but HSTS, which depends on how the request arrived."""
        out = []
        if self.content_type_options:
            out.append(("x-content-type-options", "nosniff"))
        if self.frame_options is not None:
            out.append(("x-frame-options", self.frame_options))
        if self.referrer_policy is not None:
            out.append(("referrer-policy", self.referrer_policy))
        if self.cross_origin_opener_policy is not None:
            out.append(("cross-origin-opener-policy", self.cross_origin_opener_policy))
        if self.content_security_policy is not None:
            out.append(("content-security-policy", self.content_security_policy))
        if self.permissions_policy is not None:
            out.append(("permissions-policy", self.permissions_policy))
        out.extend(self.headers.items())
        return out

    def hsts(self) -> str | None:
        if self.hsts_max_age is None:
            return None
        value = f"max-age={self.hsts_max_age}"
        if self.hsts_include_subdomains:
            value += "; includeSubDomains"
        if self.hsts_preload:
            value += "; preload"
        return value

    def as_spec(self) -> tuple:
        """The tuple the Rust server takes. `*` among the hosts means any."""
        hosts = self.allowed_hosts
        listed = [] if hosts is None or "*" in hosts else list(hosts)
        return (listed, self.https_redirect, self.response_headers(), self.hsts())
