"""Turning routes into agent-callable capabilities.

This is the point the whole design has been building towards. A handler already
declares typed path parameters, typed query parameters, a request body model, a
response model and a docstring, because the router and OpenAPI both need them.
An MCP tool needs exactly the same material, so it is derived rather than
declared again, and the two cannot drift apart.

Marking a route with `tool=True` is deliberate. Every route being callable by an
agent by default would mean an administrative delete endpoint is callable by an
agent by default.
"""

import enum
import json
import math
from typing import Any
from urllib.parse import urlencode

from . import _runtime
from ._core import Request, coerce_param
from ._response import Response
from ._routing import RouteInfo

_SCALAR_SCHEMA: dict[str, dict[str, str]] = {
    "str": {"type": "string"},
    "int": {"type": "integer"},
    "float": {"type": "number"},
    "bool": {"type": "boolean"},
    "uuid": {"type": "string", "format": "uuid"},
    "date": {"type": "string", "format": "date"},
    "datetime": {"type": "string", "format": "date-time"},
}

#: HTTP methods that only read. Used to fill in MCP's tool annotations, which
#: is how a client decides what it may call without asking permission.
_READ_ONLY = {"GET", "HEAD"}
_DESTRUCTIVE = {"DELETE"}
#: A second identical call has the same effect as one.
_IDEMPOTENT = {"GET", "HEAD", "PUT", "DELETE"}


class CapabilityError(Exception):
    """A capability could not be built or invoked."""


#: What the worker builds from the canonical text Rust returns for these.
_BUILD = {"uuid": _runtime.make_uuid, "date": _runtime.make_date,
          "datetime": _runtime.make_datetime}


def _argument(tool: str, param: Any, value: Any) -> Any:
    """A tool call's path or query argument, through the coercion a URL's
    value goes through in Rust. Without it an agent's `"abc"` reached a
    handler declared `int`, which over HTTP is a 422 before Python runs."""
    if value is None:
        if param.optional or param.presence == "omit":
            return None
        raise CapabilityError(f"{tool}: argument {param.name!r} may not be null")
    if param.repeated:
        if not isinstance(value, list):
            raise CapabilityError(f"{tool}: argument {param.name!r} must be a list")
        return [_scalar(tool, param, item) for item in value]
    return _scalar(tool, param, value)


def _text(value: Any) -> str | None:
    """A JSON scalar as a URL or a header would carry it; None for anything
    that is not one."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | str):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    return None


def _scalar(tool: str, param: Any, value: Any) -> Any:
    # JSON gives a value its type already; written out as text, it meets the
    # same parser a query string's does, so both paths accept the same things.
    raw = _text(value)
    if raw is None:
        raise CapabilityError(
            f"{tool}: argument {param.name!r} must be a single value, not {type(value).__name__}"
        )
    choices = None if param.choices is None else [str(c) for c in param.choices]
    try:
        coerced = coerce_param(param.kind, choices, raw, param.bounds_spec())
    except ValueError as exc:
        raise CapabilityError(f"{tool}: argument {param.name!r}: {exc}") from None
    build = _BUILD.get(param.kind)
    return coerced if build is None else build(coerced)


#: A parameter bound and the JSON Schema keyword that states it.
_KEYWORD = {"ge": "minimum", "gt": "exclusiveMinimum", "le": "maximum",
            "lt": "exclusiveMaximum", "min_length": "minLength", "max_length": "maxLength",
            "pattern": "pattern"}


def _plain(value: Any) -> Any:
    """A default as JSON states it: an Enum member is its value."""
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value.value if isinstance(value, enum.Enum) else value


def _param_schema(param) -> dict[str, Any]:
    schema: dict[str, Any] = dict(_SCALAR_SCHEMA[param.kind])
    if param.choices is not None:
        schema["enum"] = list(param.choices)
    for key, value in (param.bounds or {}).items():
        schema[_KEYWORD[key]] = value
    if param.repeated:
        schema = {"type": "array", "items": schema}
    if param.optional:
        schema = {"anyOf": [schema, {"type": "null"}]}
    if param.presence == "omit":
        schema["default"] = _plain(param.default)
    if param.description:
        schema["description"] = param.description
    return schema


class Capability:
    """One route, exposed as an MCP tool."""

    __slots__ = ("_body_fields", "description", "input_schema", "name", "route", "target")

    def __init__(self, route: RouteInfo, target: Any = None) -> None:
        self.route = route
        #: What runs when the tool is called: the handler inside its routers'
        #: middleware and the app's exception handlers. Without it a tool call
        #: skipped a router's auth middleware that the same route over HTTP ran.
        self.target = target
        self.name = getattr(route.fn, "__name__", "handler")
        self.description = self._describe(route)
        self._body_fields: set[str] = set()
        self.input_schema = self._build_schema(route)

    @staticmethod
    def _describe(route: RouteInfo) -> str:
        parts = [p for p in (route.summary, route.description) if p]
        if parts:
            return "\n\n".join(parts)
        # Better than an empty description, which leaves an agent guessing.
        return f"{route.method} {route.path}"

    def _build_schema(self, route: RouteInfo) -> dict[str, Any]:
        properties: dict[str, Any] = {}
        required: list[str] = []
        defs: dict[str, Any] = {}

        for param in route.params:
            if param.source == "cookie":
                # Not an argument: an agent has no cookie per call. Read from
                # the cookies of its own request, as `invoke` does.
                continue
            properties[param.name] = _param_schema(param)
            if param.source == "path" or param.presence == "required":
                required.append(param.name)

        # A form's fields are arguments exactly as a JSON body's are; only how
        # they reach the handler differs (see `invoke`).
        declared = route.body if route.body is not None else route.form
        if declared is not None:
            _, model = declared
            body_schema = model.model_json_schema(ref_template="#/$defs/{model}")
            defs.update(body_schema.pop("$defs", {}))
            # Body fields are flattened to the top level rather than nested
            # under "body". An agent filling one flat argument list is far more
            # reliable than one nesting an object it has to infer the shape of.
            for field, schema in (body_schema.get("properties") or {}).items():
                if field in properties:
                    raise CapabilityError(
                        f"{route.method} {route.path}: body field {field!r} collides "
                        f"with a path or query parameter of the same name. Rename one, "
                        f"or do not expose this route as a tool"
                    )
                properties[field] = schema
                self._body_fields.add(field)
            required.extend(body_schema.get("required") or [])

        schema: dict[str, Any] = {
            "type": "object",
            "properties": properties,
            "required": required,
        }
        if defs:
            schema["$defs"] = defs
        return schema

    def annotations(self) -> dict[str, Any]:
        """MCP hints about what calling this does.

        Inferred from the HTTP method, which already carries the intent: a GET
        reads, a DELETE destroys, a POST is neither safe nor repeatable.
        """
        method = self.route.method.upper()
        return {
            "title": self.route.summary or self.name,
            "readOnlyHint": method in _READ_ONLY,
            "destructiveHint": method in _DESTRUCTIVE,
            "idempotentHint": method in _IDEMPOTENT,
            "openWorldHint": False,
        }

    def describe(self) -> dict[str, Any]:
        """The tool definition an MCP client receives."""
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
            "annotations": self.annotations(),
        }

    def _split(self, arguments: dict[str, Any]) -> tuple[dict, dict, dict]:
        """Sort flat arguments back into path, query and body."""
        by_name = {p.name: p for p in self.route.params if p.source != "cookie"}
        path_and_query: dict[str, Any] = {}
        body: dict[str, Any] = {}
        unknown: dict[str, Any] = {}

        for key, value in arguments.items():
            if key in by_name:
                path_and_query[key] = value
            elif key in self._body_fields:
                body[key] = value
            else:
                unknown[key] = value
        return path_and_query, body, unknown

    def _header_arguments(self, headers: list | None, sent: dict[str, Any]) -> list | None:
        """The agent's headers, with each header argument in place of its own.

        Set on the request rather than only passed to the handler, so the
        router's middleware reads the same value the handler does.
        """
        given = [p for p in self.route.params if p.source == "header" and p.name in sent]
        if not given:
            return headers
        replaced = {p.wire for p in given}
        kept = [(k, v) for k, v in headers or () if k.lower() not in replaced]
        for param in given:
            value = sent[param.name]
            for item in value if isinstance(value, list) else [value]:
                if item is not None:
                    kept.append((param.wire, _text(item)))
        return kept

    def _from_request(self, request: Any, params: dict[str, Any]) -> None:
        """Header and cookie parameters the call did not give, read from the
        request as HTTP would: the agent's own headers and cookies."""
        for param in self.route.params:
            if param.source not in ("header", "cookie") or param.name in params:
                continue
            if param.source == "cookie":
                raw = request.cookies.get(param.wire)
            else:
                raw = request.header(param.wire)
                if raw is not None and param.repeated:
                    raw = [raw]
            if raw is not None:
                params[param.name] = _argument(self.name, param, raw)
            elif param.presence == "required":
                raise CapabilityError(
                    f"{self.name}: missing required {param.source} {param.wire!r}"
                )
            elif param.presence == "null":
                params[param.name] = None

    async def invoke(self, arguments: dict[str, Any], parent: Any = None) -> Any:
        """Call the handler directly, without going back out over HTTP.

        The synthesized request is what lets the same handler serve both, and
        means the body still passes through the route's own pydantic
        validation rather than a second copy of it.

        `parent` is the request that carried the call. Its headers and worker
        context are copied onto the synthesized one, so a router's middleware
        checks the credentials the agent actually sent, and the handler sees
        the same `request.state` it would over HTTP.
        """
        params, body, unknown = self._split(arguments or {})
        if unknown:
            raise CapabilityError(
                f"{self.name}: unexpected argument(s) "
                f"{', '.join(sorted(repr(k) for k in unknown))}"
            )

        missing = [
            name
            for name in self.input_schema["required"]
            if name not in params and name not in body
        ]
        if missing:
            raise CapabilityError(
                f"{self.name}: missing required argument(s) "
                f"{', '.join(repr(m) for m in missing)}"
            )

        sent = dict(params)
        for param in self.route.params:
            if param.name in params:
                params[param.name] = _argument(self.name, param, params[param.name])

        # The path as the agent wrote the values, as a URL would carry them.
        path = self.route.path
        for param in self.route.params:
            if param.source == "path" and param.name in sent:
                path = path.replace(f"{{{param.name}}}", str(sent[param.name]))
                path = path.replace(f"{{*{param.name}}}", str(sent[param.name]))

        headers = None if parent is None else list(parent.headers.items())
        headers = self._header_arguments(headers, sent)
        if self.route.form is not None:
            # A real form body, so the route's form binding, and any middleware
            # reading `request.form()`, see what an HTTP client would send.
            payload = _urlencoded(body)
            headers = [(k, v) for k, v in headers or ()
                       if k.lower() not in ("content-type", "content-length")]
            headers.append(("content-type", "application/x-www-form-urlencoded"))
        else:
            payload = json.dumps(body).encode() if body else b""
        request = Request(
            self.route.method,
            path,
            None,
            payload,
            headers,
            None if parent is None else parent._context,
            None if parent is None else parent.locals,
            None if parent is None else parent.client,
        )
        # The route's limit, which over HTTP the server checks before a worker
        # sees the request. A tool call arrives inside `/mcp`, past that
        # check, so it is made here: an agent must not be able to call a
        # limited route without limit by calling it as a tool. One keyed on
        # the caller is the route's gate's to spend, once it knows who that is.
        limit = self.route.rate_limit
        if limit is not None and not (limit.key == "principal" and self.route.auth is not None):
            wait = limit._limiter.take(request)
            if wait is None and limit.shared is not None and self.route.auth is None:
                # With auth=, the route's gate spends the shared half.
                material = limit._limiter.shared_key(request)
                wait = await limit.shared.take(material)
            if wait is not None:
                return _limited(wait)
        self._from_request(request, params)
        target = self.target if self.target is not None else self.route.target
        result = await target(request, **params)
        # Work the tool set aside runs after the `/mcp` response, as it would
        # after its own over HTTP: handed to the request that carried the call.
        # Not reached when the tool raised, so a failed call's work is dropped.
        if parent is not None:
            for fn, args, kwargs in request._take_after():
                parent.after_response(fn, *args, **kwargs)
        return result


def _urlencoded(fields: dict[str, Any]) -> bytes:
    """Tool arguments as a form body: a list as a repeated field, a boolean as
    `true`/`false`, which the form's model reads back, and None left out, as
    a browser leaves out a field with no value."""
    pairs: list[tuple[str, str]] = []
    for name, value in fields.items():
        for item in value if isinstance(value, list) else [value]:
            if item is None:
                continue
            pairs.append((name, ("true" if item else "false") if isinstance(item, bool)
                          else str(item)))
    return urlencode(pairs).encode()


def _limited(wait: float) -> Response:
    """The tool-call twin of the server's `429`, rounded up the same way."""
    from ._errors import PROBLEM, problem

    return Response(problem(429, "rate limit exceeded"), status=429, content_type=PROBLEM,
                    headers={"retry-after": str(max(1, math.ceil(wait)))})


def build(routes: list[RouteInfo], compose: Any = None) -> dict[str, Capability]:
    """Capabilities for every route that asked to be one."""
    capabilities: dict[str, Capability] = {}
    for route in routes:
        if not route.tool or route.websocket:
            continue
        capability = Capability(route, None if compose is None else compose(route))
        if capability.name in capabilities:
            raise CapabilityError(
                f"two routes export a tool named {capability.name!r}; "
                f"tool names come from the handler name, so rename one"
            )
        capabilities[capability.name] = capability
    return capabilities
