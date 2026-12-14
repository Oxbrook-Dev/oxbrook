#!/usr/bin/env python3
"""Query parameter binding: types, defaults, optionality, and error shapes.

Also header and cookie parameters (I-155), which take the same types and
constraints and are coerced by the same code, from a different place.
"""
import datetime
import sys
import threading
import uuid

import httpx
from oxbrook import App, Request

PORT = 8799
BASE = f"http://127.0.0.1:{PORT}"

app = App()


@app.get("/search")
async def search(_: Request, q: str, limit: int = 10, exact: bool = False):
    return {"q": q, "limit": limit, "exact": exact,
            "types": [type(q).__name__, type(limit).__name__, type(exact).__name__]}


@app.get("/maybe")
async def maybe(_: Request, cursor: str | None):
    return {"cursor": cursor, "is_none": cursor is None}


@app.get("/mixed/{group}")
async def mixed(_: Request, group: str, page: int = 1):
    return {"group": group, "page": page}


@app.get("/typed")
async def typed(
    _: Request,
    ident: uuid.UUID,
    day: datetime.date,
    at: datetime.datetime | None = None,
):
    return {
        "ident": str(ident),
        "ident_type": type(ident).__name__,
        "day": day.isoformat(),
        "day_type": type(day).__name__,
        "at": at.isoformat() if at else None,
    }


@app.get("/many")
# A list default is how an optional repeated parameter is declared, which is
# the thing under test here.
async def many(_: Request, tag: list[str], n: list[int] = []):  # noqa: B006
    return {"tag": tag, "n": n, "n_types": sorted({type(v).__name__ for v in n})}


@app.get("/ratio")
async def ratio(_: Request, value: float = 0.5):
    return {"value": value}


CASES = [
    ("/search?q=abc", 200, {"q": "abc", "limit": 10, "exact": False}),
    ("/search?q=abc&limit=5", 200, {"q": "abc", "limit": 5}),
    ("/search?q=abc&exact=true", 200, {"exact": True}),
    ("/search?q=abc&exact=yes", 200, {"exact": True}),
    ("/search?q=abc&exact=off", 200, {"exact": False}),
    ("/search?q=a%20b", 200, {"q": "a b"}),
    ("/search?q=a+b", 200, {"q": "a b"}),
    ("/search?q=abc&limit=5&limit=9", 200, {"limit": 5}),
    ("/search", 422, None),
    ("/search?q=abc&limit=x", 422, None),
    ("/search?q=abc&exact=maybe", 422, None),
    ("/maybe", 200, {"cursor": None, "is_none": True}),
    ("/maybe?cursor=abc", 200, {"cursor": "abc", "is_none": False}),
    ("/mixed/alpha", 200, {"group": "alpha", "page": 1}),
    ("/mixed/alpha?page=3", 200, {"group": "alpha", "page": 3}),
    ("/ratio", 200, {"value": 0.5}),
    ("/ratio?value=2.25", 200, {"value": 2.25}),
    ("/ratio?value=nope", 422, None),
    # UUID, date and datetime are validated in Rust, so a bad one never
    # reaches a handler.
    ("/typed?ident=f47ac10b-58cc-4372-a567-0e02b2c3d479&day=2026-09-06", 200,
     {"ident_type": "UUID", "day_type": "date", "day": "2026-09-06"}),
    ("/typed?ident=nope&day=2026-09-06", 422, None),
    ("/typed?ident=f47ac10b-58cc-4372-a567-0e02b2c3d479&day=not-a-date", 422, None),
    # A real calendar check, not a shape check.
    ("/typed?ident=f47ac10b-58cc-4372-a567-0e02b2c3d479&day=2026-02-30", 422, None),
    ("/typed?ident=f47ac10b-58cc-4372-a567-0e02b2c3d479&day=2026-09-06"
     "&at=2026-09-06T14:30:00Z", 200, {"at": "2026-09-06T14:30:00+00:00"}),
    # Found by fuzzing (I-179). Rust parsed year 0 and offsets up to 25:59,
    # which Python's constructors refuse: each answered 500 and kept its
    # concurrency slot for good, so a handful of requests stopped the server.
    ("/typed?ident=f47ac10b-58cc-4372-a567-0e02b2c3d479&day=0000-01-01", 422, None),
    ("/typed?ident=f47ac10b-58cc-4372-a567-0e02b2c3d479&day=2026-09-06"
     "&at=0000-12-31T23:00:00-05:00", 422, None),
    ("/typed?ident=f47ac10b-58cc-4372-a567-0e02b2c3d479&day=2026-09-06"
     "&at=2026-09-06T14:30:00%2B24:00", 422, None),
    ("/typed?ident=f47ac10b-58cc-4372-a567-0e02b2c3d479&day=2026-09-06"
     "&at=2026-09-06T14:30:00%2B23:59", 200, {"at": "2026-09-06T14:30:00+23:59"}),
    ("/typed?ident=f47ac10b-58cc-4372-a567-0e02b2c3d479&day=9999-12-31", 200,
     {"day": "9999-12-31"}),
    # The fraction was dropped on the way to Python, so .5 became .0.
    ("/typed?ident=f47ac10b-58cc-4372-a567-0e02b2c3d479&day=2026-09-06"
     "&at=2026-09-06T14:30:00.5Z", 200, {"at": "2026-09-06T14:30:00.500000+00:00"}),
    ("/typed?ident=f47ac10b-58cc-4372-a567-0e02b2c3d479&day=2026-09-06"
     "&at=2026-09-06T14:30:00.123456789", 200, {"at": "2026-09-06T14:30:00.123456"}),
    # Repeated keys become a list rather than the first value winning.
    ("/many?tag=a&tag=b&n=1&n=2", 200, {"tag": ["a", "b"], "n": [1, 2]}),
    ("/many?tag=solo", 200, {"tag": ["solo"], "n": []}),
    ("/many", 422, None),
    ("/many?tag=a&n=x", 422, None),
]


def registration_checks() -> list[str]:
    failures = []

    def unannotated():
        bad = App()

        @bad.get("/x")
        async def h(_: Request, q):
            return {}

    def unsupported():
        bad = App()

        @bad.get("/x")
        async def h(_: Request, q: dict):
            return {}

    # Constraints are enforced now (constraints_checks); what is still refused
    # is metadata that would register and do nothing, or that cannot apply.
    import datetime as dt
    from typing import Annotated, Literal

    import annotated_types as at
    from pydantic import Field

    def refused(annotation, default=None):
        def declare():
            bad = App()

            @bad.get("/x")
            async def h(_: Request, v: annotation = default):
                return {}
        return declare

    cases = [("unannotated query param", unannotated),
             ("unsupported query type", unsupported),
             ("multiple_of, which is not enforced", refused(Annotated[int, Field(multiple_of=2)])),
             ("a length on an int", refused(Annotated[int, Field(max_length=3)])),
             ("a bound on a str", refused(Annotated[str, Field(ge=1)])),
             ("a bound on a date", refused(Annotated[dt.date, at.Gt(1)])),
             ("a constraint on the list itself",
              refused(Annotated[list[int], Field(max_length=3)], [])),
             ("a default inside Field", refused(Annotated[int, Field(default=3)])),
             ("a pattern that does not compile", refused(Annotated[str, Field(pattern="(")])),
             ("a constraint on a Literal",
              refused(Annotated[Literal["a", "b"], Field(max_length=3)]))]
    for label, fn in cases:
        try:
            fn()
            failures.append(f"{label}: no error raised")
        except TypeError:
            pass
        except Exception as e:
            failures.append(f"{label}: raised {type(e).__name__}: {e}")
    return failures


def choices_checks() -> list[str]:
    """`Literal` and `Enum` parameters: allowed values checked in Rust, the
    handler given the Enum member, the values in OpenAPI and tool schemas.
    All four declarations used to be refused at registration."""
    import enum
    from typing import Literal

    from oxbrook.testing import TestClient

    class Status(enum.StrEnum):
        OPEN = "open"
        CLOSED = "closed"

    class Priority(enum.IntEnum):
        LOW = 1
        HIGH = 3

    class Colour(enum.Enum):          # a plain Enum with string values
        RED = "red"
        BLUE = "blue"

    choices = App()

    @choices.get("/tickets", tool=True)
    async def tickets(_: Request, status: Status = Status.OPEN,
                      priority: Priority | None = None,
                      sort: Literal["new", "old"] = "new",
                      size: Literal[10, 50] = 10,
                      colour: list[Colour] = []):  # noqa: B006
        return {"status": [type(status).__name__, status.value],
                "priority": None if priority is None
                else [type(priority).__name__, priority.value],
                "sort": sort, "size": [type(size).__name__, size],
                "colour": [[type(c).__name__, c.value] for c in colour]}

    @choices.get("/boards/{kind}")
    async def board(_: Request, kind: Literal["kanban", "list"]):
        return {"kind": kind}

    failures: list[str] = []

    def want(cond: bool, msg: str) -> None:
        if not cond:
            failures.append(msg)

    for label, declare in [
        ("a mixed Literal", lambda: Literal["a", 1]),
        ("a bool Literal", lambda: Literal[True, False]),
        ("a float Enum", lambda: enum.Enum("F", {"A": 1.5})),
    ]:
        bad = App()
        try:
            annotation = declare()

            @bad.get("/x")
            async def h(_: Request, v: annotation):
                return {}

            failures.append(f"{label}: registered")
        except TypeError:
            pass

    with TestClient(choices) as client:
        got = client.get("/tickets").json()
        want(got == {"status": ["Status", "open"], "priority": None, "sort": "new",
                     "size": ["int", 10], "colour": []}, f"defaults: {got}")
        got = client.get("/tickets?status=closed&priority=3&sort=old&size=50"
                         "&colour=red&colour=blue").json()
        want(got == {"status": ["Status", "closed"], "priority": ["Priority", 3],
                     "sort": "old", "size": ["int", 50],
                     "colour": [["Colour", "red"], ["Colour", "blue"]]},
             f"every value given: {got}")
        # An int choice is compared after coercion, so 03 is 3.
        want(client.get("/tickets?priority=03").json().get("priority") == ["Priority", 3],
             "an int choice was compared as text")
        for query, name in [("status=pending", "status"), ("priority=2", "priority"),
                            ("priority=x", "priority"), ("sort=NEW", "sort"),
                            ("size=20", "size"), ("colour=red&colour=green", "colour")]:
            r = client.get(f"/tickets?{query}")
            want(r.status_code == 422, f"?{query} answered {r.status_code}")
            if r.status_code == 422:
                error = r.json()["errors"][0]
                want(error["loc"] == ["query", name], f"?{query}: loc {error['loc']}")
        r = client.get("/tickets?status=pending")
        want("'open'" in r.text and "'closed'" in r.text,
             f"the 422 does not name the allowed values: {r.text}")
        want(client.get("/boards/kanban").json() == {"kind": "kanban"}, "a path Literal")
        want(client.get("/boards/grid").status_code == 422, "a path Literal let grid in")

        doc = client.get("/openapi.json").json()
        params = {p["name"]: p["schema"]
                  for p in doc["paths"]["/tickets"]["get"]["parameters"]}
        want(params["status"] == {"type": "string", "enum": ["open", "closed"],
                                  "default": "open"}, f"status schema: {params['status']}")
        want(params["priority"] == {"anyOf": [{"type": "integer", "enum": [1, 3]},
                                              {"type": "null"}], "default": None},
             f"priority schema: {params['priority']}")
        want(params["size"].get("enum") == [10, 50], f"size schema: {params['size']}")
        want(params["colour"] == {"type": "array",
                                  "items": {"type": "string", "enum": ["red", "blue"]},
                                  "default": []}, f"colour schema: {params['colour']}")

        tools = {t["name"]: t for t in client.mcp("tools/list", {})["tools"]}
        schema = tools["tickets"]["inputSchema"]["properties"]
        want(schema["status"].get("enum") == ["open", "closed"],
             f"tool schema for status: {schema['status']}")
        got = client.call_tool("tickets", {"status": "closed", "priority": 1,
                                           "colour": ["blue"]})
        want(got["status"] == ["Status", "closed"] and got["priority"] == ["Priority", 1]
             and got["colour"] == [["Colour", "blue"]], f"tool call: {got}")
        for arguments in ({"status": "pending"}, {"priority": 2}, {"sort": "NEW"},
                          {"colour": ["green"]}):
            try:
                client.call_tool("tickets", arguments)
                failures.append(f"a tool call with {arguments} was accepted")
            except RuntimeError:
                pass
    return failures


def constraints_checks() -> list[str]:
    """`ge`, `gt`, `le`, `lt`, `min_length`, `max_length` and `pattern` on a
    path or query parameter, checked in Rust with the rest of coercion, shown
    in OpenAPI and tool schemas, and applied to tool calls. They used to be
    ignored (I-159), then refused."""
    from typing import Annotated

    import annotated_types as at
    from oxbrook.testing import TestClient
    from pydantic import Field

    limits = App()

    @limits.get("/page", tool=True)
    async def page(_: Request,
                   limit: Annotated[int, Field(ge=1, le=100, description="Page size")] = 50,
                   ratio: Annotated[float, at.Gt(0), at.Lt(1)] | None = None,
                   code: Annotated[str, Field(min_length=2, max_length=4,
                                              pattern="^[A-Z]+$")] | None = None,
                   tag: list[Annotated[str, Field(max_length=3)]] = []):  # noqa: B006
        return {"limit": limit, "ratio": ratio, "code": code, "tag": tag}

    @limits.get("/users/{user_id}")
    async def user(_: Request, user_id: Annotated[int, Field(gt=0)]):
        return {"id": user_id}

    failures: list[str] = []

    def want(cond: bool, msg: str) -> None:
        if not cond:
            failures.append(msg)

    with TestClient(limits) as client:
        want(client.get("/page").json()["limit"] == 50, "a constrained default broke")
        got = client.get("/page?limit=100&ratio=0.5&code=AB&tag=abc&tag=x").json()
        want(got == {"limit": 100, "ratio": 0.5, "code": "AB", "tag": ["abc", "x"]},
             f"values inside the bounds: {got}")
        for query, kind, words in [
            ("limit=0", "greater_than_equal", "greater than or equal to 1"),
            ("limit=101", "less_than_equal", "less than or equal to 100"),
            ("ratio=0", "greater_than", "greater than 0"),
            ("ratio=1", "less_than", "less than 1"),
            ("code=A", "string_too_short", "at least 2 characters"),
            ("code=ABCDE", "string_too_long", "at most 4 characters"),
            ("code=ab", "string_pattern_mismatch", "^[A-Z]+$"),
            ("tag=abcd", "string_too_long", "at most 3 characters"),
        ]:
            r = client.get(f"/page?{query}")
            want(r.status_code == 422, f"?{query} answered {r.status_code}")
            if r.status_code == 422:
                error = r.json()["errors"][0]
                want(error["type"] == kind and words in error["msg"],
                     f"?{query}: {error}")
        # Characters, not bytes, as pydantic counts them.
        want(client.get("/page?tag=%C3%A9%C3%A9%C3%A9").status_code == 200,
             "max_length counted bytes")
        want(client.get("/users/0").status_code == 422, "a path bound was not enforced")
        want(client.get("/users/5").json() == {"id": 5}, "a path bound refused 5")

        doc = client.get("/openapi.json").json()
        params = {p["name"]: p for p in doc["paths"]["/page"]["get"]["parameters"]}
        want(params["limit"]["schema"] == {"type": "integer", "minimum": 1, "maximum": 100,
                                           "default": 50}, f"limit: {params['limit']}")
        want(params["limit"].get("description") == "Page size",
             f"a Field description is not documented: {params['limit']}")
        want(params["ratio"]["schema"]["anyOf"][0] == {"type": "number",
                                                       "exclusiveMinimum": 0,
                                                       "exclusiveMaximum": 1},
             f"ratio: {params['ratio']}")
        want(params["code"]["schema"]["anyOf"][0] == {"type": "string", "minLength": 2,
                                                      "maxLength": 4, "pattern": "^[A-Z]+$"},
             f"code: {params['code']}")
        want(params["tag"]["schema"]["items"] == {"type": "string", "maxLength": 3},
             f"tag: {params['tag']}")

        tools = {t["name"]: t for t in client.mcp("tools/list", {})["tools"]}
        schema = tools["page"]["inputSchema"]["properties"]
        want(schema["limit"].get("maximum") == 100, f"tool schema: {schema['limit']}")
        want(client.call_tool("page", {"limit": 7})["limit"] == 7, "a tool call in bounds")
        for arguments in ({"limit": 0}, {"code": "ab"}, {"tag": ["abcd"]}):
            try:
                client.call_tool("page", arguments)
                failures.append(f"a tool call with {arguments} was accepted")
            except RuntimeError:
                pass
    return failures


def headers_and_cookies_checks() -> list[str]:
    """I-155: `Header()` and `Cookie()` arguments, coerced in Rust like path
    and query ones, a 422 when missing or malformed, in OpenAPI under the
    name the client sends, and tool arguments (headers) or read from the
    agent's own request (cookies) over MCP. Before, a handler read
    `request.headers` by hand and none of this held."""
    from typing import Annotated, Literal

    from oxbrook import Cookie, Header, Router
    from oxbrook.testing import TestClient
    from pydantic import BaseModel, Field

    failures: list[str] = []

    def want(cond: bool, msg: str) -> None:
        if not cond:
            failures.append(msg)

    seen: list[str | None] = []
    api = App()
    tickets = Router()

    # A router's middleware, which a tool call runs as HTTP does; the app's
    # wraps the `/mcp` request itself.
    @tickets.middleware
    async def record(request, call_next):
        seen.append(request.header("idempotency-key"))
        return await call_next(request)

    @tickets.post("/tickets", tool=True)
    async def create(_: Request,
                     idempotency_key: str | None = Header(None),
                     x_priority: Annotated[int, Header(), Field(ge=1, le=5)] = 3,
                     mode: Literal["fast", "slow"] = Header("fast"),
                     tags: list[str] = Header([], alias="X-Tag"),
                     theme: str = Cookie("light")):
        return {"key": idempotency_key, "priority": x_priority, "mode": mode, "tags": tags,
                "theme": theme}

    api.include(tickets)

    @api.get("/trace")
    async def trace(request: Request, x_request_id: uuid.UUID = Header(),
                    session: Annotated[str, Cookie(alias="sid")] = "none"):
        return {"id": str(x_request_id), "type": type(x_request_id).__name__,
                "session": session, "cookies": request.cookies}

    with TestClient(api) as client:
        got = client.post("/tickets").json()
        want(got == {"key": None, "priority": 3, "mode": "fast", "tags": [], "theme": "light"},
             f"defaults carried by the markers: {got}")
        got = client.post("/tickets", headers=[
            ("IDEMPOTENCY-KEY", "k1"), ("x-priority", "5"), ("mode", "slow"),
            ("x-tag", "a"), ("X-Tag", "b, c")], cookies={"theme": "dark"}).json()
        want(got == {"key": "k1", "priority": 5, "mode": "slow", "tags": ["a", "b, c"],
                     "theme": "dark"}, f"read from the request: {got}")

        for headers, kind in [({"x-priority": "x"}, "header_param_parsing"),
                              ({"x-priority": "9"}, "less_than_equal"),
                              ({"mode": "warp"}, "literal_error")]:
            r = client.post("/tickets", headers=headers)
            errors = r.json().get("errors") or [{}]
            want(r.status_code == 422 and errors[0].get("type") == kind
                 and errors[0].get("loc", [None])[0] == "header",
                 f"{headers}: {r.status_code} {errors}")

        r = client.get("/trace")
        errors = r.json().get("errors") or [{}]
        want(r.status_code == 422 and errors[0].get("loc") == ["header", "x-request-id"]
             and errors[0].get("type") == "missing", f"a required header: {r.json()}")
        ident = "F47AC10B-58CC-4372-A567-0E02B2C3D479"
        got = client.get("/trace", headers={"X-Request-ID": ident,
                                            "Cookie": "sid=first; other=1; sid=second"}).json()
        want(got["id"] == ident.lower() and got["type"] == "UUID",
             f"a UUID header, canonicalised: {got}")
        want(got["session"] == "first" and got["cookies"].get("sid") == "first",
             f"the first of a repeated cookie, both ways: {got}")

        spec = client.get("/openapi.json").json()["paths"]
        params = {p["name"]: p for p in spec["/tickets"]["post"]["parameters"]}
        want(params.get("idempotency-key", {}).get("in") == "header"
             and params.get("x-tag", {}).get("in") == "header"
             and params.get("theme", {}).get("in") == "cookie",
             f"OpenAPI names and places: {sorted(params)}")
        want(params.get("x-priority", {}).get("schema", {}).get("maximum") == 5,
             f"a header's bounds in OpenAPI: {params.get('x-priority')}")
        trace_params = {p["name"]: p for p in spec["/trace"]["get"]["parameters"]}
        want(trace_params.get("x-request-id", {}).get("required") is True
             and trace_params.get("sid", {}).get("in") == "cookie",
             f"a required header, an aliased cookie: {trace_params}")

        schema = client.mcp("tools/list", {})["tools"][0]["inputSchema"]["properties"]
        want("idempotency_key" in schema and "theme" not in schema,
             f"tool arguments: {sorted(schema)}")
        seen.clear()
        got = client.call_tool("create", {"idempotency_key": "agent-1", "x_priority": 2},
                               headers={"Idempotency-Key": "own"})
        want(got["key"] == "agent-1" and got["priority"] == 2,
             f"a header given as a tool argument: {got}")
        want(seen == ["agent-1"], f"middleware must read the argument too: {seen}")
        got = client.call_tool("create", {}, headers={"Idempotency-Key": "own",
                                                      "Cookie": "theme=dark"})
        want(got["key"] == "own" and got["theme"] == "dark",
             f"left out, read from the agent's request: {got}")
        for arguments in ({"x_priority": 9}, {"theme": "dark"}, {"mode": "warp"}):
            try:
                client.call_tool("create", arguments)
                failures.append(f"a tool call with {arguments} was accepted")
            except RuntimeError:
                pass

    class Body(BaseModel):
        x: int

    refused = {
        "Authorization": lambda: _register(
            lambda _, authorization: None, authorization=(str, Header())),
        "the Cookie header": lambda: _register(
            lambda _, cookie: None, cookie=(str, Header())),
        "a path parameter": lambda: _register(
            lambda _, item_id: None, path="/x/{item_id}", item_id=(str, Header())),
        "a list cookie": lambda: _register(
            lambda _, ids: None, ids=(list[str], Cookie())),
        "a body model": lambda: _register(lambda _, body: None, body=(Body, Header())),
        "two reading one header": lambda: _register(
            lambda _, a, b: None, a=(str, Header(alias="x-a")), b=(str, Header(alias="X-A"))),
        "a default inside Annotated": lambda: _register(
            lambda _, a: None, a=(Annotated[str, Header("x")], inspect_empty)),
        "a bad alias": lambda: Header(alias="x a"),
        "a constraint Rust cannot check": lambda: _register(
            lambda _, a: None, a=(Annotated[int, Field(multiple_of=2)], Header())),
    }
    for label, attempt in refused.items():
        try:
            attempt()
            failures.append(f"{label} was accepted")
        except (TypeError, ValueError):
            pass

    print(f"headers and cookies: {'PASS' if not failures else 'FAIL'}")
    return failures


inspect_empty = __import__("inspect").Parameter.empty


def _register(fn, path: str = "/x", **declared) -> None:
    """Register `fn` with each argument given (annotation, default)."""
    import inspect

    parameters = [inspect.Parameter("_", inspect.Parameter.POSITIONAL_OR_KEYWORD,
                                    annotation=Request)]
    for name, (annotation, default) in declared.items():
        parameters.append(inspect.Parameter(name, inspect.Parameter.POSITIONAL_OR_KEYWORD,
                                            annotation=annotation, default=default))

    async def handler(*args, **kwargs):
        return None

    handler.__signature__ = inspect.Signature(parameters)
    handler.__annotations__ = {p.name: p.annotation for p in parameters}
    App().get(path)(handler)


def conversion_failure_checks() -> list[str]:
    """A parameter Python refuses to build costs one 500, not the slot.

    Building a handler's arguments raised after the request had claimed its
    slot, and the drain returned early, so the slot was never released and
    the rest of the batch waited for the next wake. Demonstrated with year 0
    (above) against max_concurrency=2: two requests, and every later one was
    a 503. Simulated here with a constructor that always refuses, so it holds
    for whatever input next gets past Rust and not Python.
    """
    from oxbrook import _runtime
    from oxbrook.testing import TestClient

    failures: list[str] = []
    leak = App(openapi_url=None, docs_url=None, mcp_url=None)

    @leak.get("/day")
    async def day(_: Request, d: datetime.date):
        return {"d": d.isoformat()}

    @leak.get("/ok")
    async def ok(_: Request):
        return {}

    def refuse(text):
        raise ValueError(f"refused {text}")

    real, _runtime.make_date = _runtime.make_date, refuse
    try:
        with TestClient(leak, workers=1, max_concurrency=2) as c:
            codes = [c.get("/day", params={"d": "2026-01-01"}).status_code for _ in range(5)]
            after = [c.get("/ok").status_code for _ in range(3)]
            body = c.get("/day", params={"d": "2026-01-01"}).text
    finally:
        _runtime.make_date = real
    if codes != [500] * 5:
        failures.append(f"a parameter Python refused answered {codes}, not 500 each time")
    if after != [200] * 3:
        failures.append(f"after refused parameters, a plain route answered {after}: slots leaked")
    if "refused" in body:
        failures.append("the constructor's exception text reached the client")
    print(f"conversion failures: {'PASS' if not failures else 'FAIL'}")
    return failures


def main() -> None:
    failures = (registration_checks() + choices_checks() + constraints_checks()
                + headers_and_cookies_checks() + conversion_failure_checks())
    print(f"registration and choices checks: {'PASS' if not failures else 'FAIL'}")

    threading.Thread(target=lambda: app.run(port=PORT), daemon=True).start()
    for _ in range(100):
        try:
            httpx.get(f"{BASE}/ratio", timeout=0.3)
            break
        except Exception:
            threading.Event().wait(0.1)

    with httpx.Client(base_url=BASE, timeout=5) as c:
        for path, want_status, want in CASES:
            r = c.get(path)
            label = f"GET {path}"
            if r.status_code != want_status:
                failures.append(f"{label}: got {r.status_code}, expected {want_status}")
                continue
            if want_status == 422:
                body = r.json()
                if not body.get("errors"):
                    failures.append(f"{label}: 422 body has no 'errors'")
                elif body["errors"][0]["loc"][0] != "query":
                    failures.append(f"{label}: 422 loc is {body['errors'][0]['loc']!r}")
            if want:
                got = r.json()
                for k, v in want.items():
                    if got.get(k) != v:
                        failures.append(f"{label}: {k}={got.get(k)!r}, expected {v!r}")

        types_ok = c.get("/search?q=a&limit=2&exact=1").json()["types"]
        if types_ok != ["str", "int", "bool"]:
            failures.append(f"coerced types were {types_ok}")

    print(f"http checks ({len(CASES)} cases): {'PASS' if not failures else 'FAIL'}")
    if failures:
        print("\nfailures:")
        for f in failures:
            print(f"  - {f}")
    print("\nRESULT:", "FAIL" if failures else "PASS")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
