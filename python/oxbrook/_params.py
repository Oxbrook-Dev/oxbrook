"""`Header()` and `Cookie()`: arguments read from a request's headers and cookies.

They are parameters like path and query ones, coerced and checked in Rust
before the handler runs, so a malformed or missing value is a `422` rather
than a string the handler has to parse, and they appear in the OpenAPI
document. Only where the value comes from differs.
"""

import inspect
import re
from typing import Any

_REQUIRED = inspect.Parameter.empty

#: RFC 9110's token: what a header name, and a cookie name, may be made of.
_TOKEN = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")


class _Marker:
    __slots__ = ("alias", "default")
    source = ""

    def __init__(self, default: Any = _REQUIRED, *, alias: str | None = None) -> None:
        if alias is not None and (not isinstance(alias, str) or not _TOKEN.match(alias)):
            raise ValueError(
                f"{type(self).__name__} alias {alias!r} is not a valid {self.source} name"
            )
        self.default = default
        self.alias = alias

    def __repr__(self) -> str:
        parts = [] if self.default is _REQUIRED else [repr(self.default)]
        if self.alias is not None:
            parts.append(f"alias={self.alias!r}")
        return f"{type(self).__name__}({', '.join(parts)})"


class Header(_Marker):
    """Read an argument from a request header.

        @app.post("/tickets", status=201)
        async def create(request: Request, ticket: TicketIn,
                         idempotency_key: str | None = Header(None)): ...

    The header's name is the argument's, with `_` written as `-` and compared
    without regard to case, so `idempotency_key` reads `Idempotency-Key`.
    `alias=` names it outright, for a header whose name does not map.

    The argument takes the types a query parameter does: `str`, `int`,
    `float`, `bool`, `UUID`, `date`, `datetime`, a `Literal` or an `Enum`,
    with the same constraints in `Annotated[...]`. `list[T]` collects every
    occurrence of the header; a comma inside one value is left alone. With no
    default the header is required, and a request without it is a `422`.

    `Header(...)` may be the default or sit in `Annotated[str, Header()]`,
    with the default then given as the parameter's own.

    `Authorization` cannot be read this way: a route's `auth=` owns it, and a
    route reading the credential itself would be one no scheme checks. Take
    who authenticated with `Depends(principal)` instead. Read
    cookies with `Cookie()`, not the `Cookie` header.

    A route exposed to agents takes a header parameter as a tool argument, so
    an agent can send a value per call, such as an idempotency key; one it
    leaves out is read from the headers of its own request, as over HTTP.
    """

    __slots__ = ()
    source = "header"


class Cookie(_Marker):
    """Read an argument from a request cookie.

        @app.get("/preferences")
        async def preferences(request: Request, theme: str = Cookie("light")): ...

    The cookie's name is the argument's; `alias=` names it outright. The value
    is taken as the client sent it, with no unquoting or decoding, and when a
    name is sent twice the first wins, which is the one a browser sends for the
    most specific path. Types, constraints and defaults are those of `Header()`,
    except that a cookie has one value, so `list[T]` is refused.

    A cookie is not a tool argument: an agent has no cookie per call. Over MCP
    the value is read from the cookies of the agent's own request.

    For a signed session, use `Sessions`, which verifies the cookie it reads.
    """

    __slots__ = ()
    source = "cookie"


#: Header names a `Header()` parameter may not read, and what to use instead.
REFUSED_HEADERS = {
    "authorization": "a route's auth= owns it; take the principal with "
                     "Depends(principal) from oxbrook.auth",
    "cookie": "read a cookie with Cookie()",
}


def wire_name(marker: _Marker, name: str) -> str:
    """The header or cookie a marker reads for the argument `name`."""
    if marker.alias is not None:
        return marker.alias.lower() if marker.source == "header" else marker.alias
    return name.replace("_", "-").lower() if marker.source == "header" else name
