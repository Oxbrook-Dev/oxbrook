"""Turning a handler signature into a route.

Path parameters are declared in the path as `{name}`, or `{*name}` to capture
the rest of the path. Any other argument is a query parameter, unless it is
annotated with a pydantic model, in which case it binds the request body.

Types come from the handler's annotations. Path and query parameters are coerced
by the Rust router before a worker is ever woken; bodies are validated by
pydantic on the worker thread.

Everything here runs once, at registration. Mistakes surface at import time with
a message naming the handler, rather than as a confusing 500 later.
"""

import datetime as _datetime
import enum
import functools
import inspect
import re
import types
import typing
import uuid as _uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from . import _blocking
from ._auth import UNSET as _UNSET
from ._bodies import BodyStream, Stream
from ._depends import Depends
from ._depends import bind as bind_dependencies
from ._errors import HTTPError
from ._forms import Form, has_files
from ._middleware import Reply
from ._params import REFUSED_HEADERS, Cookie, Header, wire_name
from ._response import File, Response, StreamingResponse
from ._schema import (
    HAVE_PYDANTIC,
    RequestValidationError,
    ValidationError,
    is_model,
    validation_body,
)
from ._sse import SSE

# Matches {name} and {*name}. Deliberately strict: an unbalanced or oddly named
# placeholder should be a clear error, not a route that silently never matches.
_PLACEHOLDER = re.compile(r"\{(\*?)([A-Za-z_][A-Za-z0-9_]*)\}")

# Types the Rust side knows how to coerce. Keep in sync with ParamKind in
# src/router.rs. The richer three are validated in Rust and built into Python
# objects on the worker thread.
_SUPPORTED: dict[Any, str] = {
    str: "str",
    int: "int",
    float: "float",
    bool: "bool",
    _uuid.UUID: "uuid",
    # datetime is a subclass of date, so order matters only to a reader; the
    # lookup is by exact type.
    _datetime.datetime: "datetime",
    _datetime.date: "date",
}

_EMPTY = inspect.Parameter.empty

#: RFC 9110's token: what a header name and a cookie name may be made of.
_TOKEN = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")


@dataclass(slots=True)
class ParamInfo:
    name: str
    kind: str
    source: str  # "path", "query", "header" or "cookie"
    presence: str  # "required", "omit" or "null"
    annotation: Any = str
    default: Any = None
    optional: bool = False
    repeated: bool = False
    """`list[T]`: collect every occurrence rather than the first."""
    choices: tuple[Any, ...] | None = None
    """The only values allowed, for `Literal[...]` and `Enum` parameters."""
    enum: Any = None
    """The `Enum` class a validated value is turned into, if any."""
    bounds: dict[str, Any] | None = None
    """`ge`, `max_length`, `pattern` and the rest, from `Annotated[...]`."""
    description: str | None = None
    """From `Field(description=...)`, for OpenAPI and tool schemas."""
    key: str | None = None
    """What the request calls it, when that is not `name`: a header's
    lowercased name, or a cookie's."""

    @property
    def wire(self) -> str:
        """The name the client sends: a header, a cookie, or the name itself."""
        return self.key or self.name

    def bounds_spec(self) -> tuple | None:
        """The bounds as Rust takes them: (ge, gt, le, lt, min, max, pattern)."""
        b = self.bounds
        if not b:
            return None
        ge, gt, le, lt = (None if b.get(k) is None else float(b[k])
                          for k in ("ge", "gt", "le", "lt"))
        return (ge, gt, le, lt, b.get("min_length"), b.get("max_length"), b.get("pattern"))

    def as_spec(self) -> tuple:
        """The tuple the Rust router expects."""
        choices = None if self.choices is None else [str(c) for c in self.choices]
        return (self.name, self.kind, self.source, self.presence, self.repeated, choices,
                self.bounds_spec(), self.wire)


@dataclass(slots=True)
class RouteInfo:
    method: str
    path: str
    fn: Callable[..., Any]
    """The function the user wrote, kept for documentation."""
    target: Callable[..., Any]
    """What actually runs, which wraps `fn` when there is a body to validate."""
    params: list[ParamInfo] = field(default_factory=list)
    body: tuple[str, Any] | None = None
    form: tuple[str, Any] | None = None
    """(argument, model) for a pydantic model bound from a form body."""
    stream: str | None = None
    """The argument that receives a `BodyStream`, which makes the route stream."""
    stream_types: Any = None
    """The `Stream(...)` marker that declared the stream's media types, if any."""
    dependencies: dict[str, Any] = field(default_factory=dict)
    response_model: Any = None
    status: int | None = None
    """`status=`: the status a bare return value gets."""
    responses: dict[int, str] = field(default_factory=dict)
    """`responses=`: the error statuses the route answers, and why."""
    returns_none: bool = False
    """Annotated `-> None`, so documented as 204."""
    summary: str = ""
    description: str = ""
    websocket: bool = False
    authorizer: Any = None
    """Runs before the handshake; may refuse the upgrade."""
    tool: bool = False
    """Exposed to agents over MCP. Opt-in, never the default."""
    blocking: bool = False
    """Runs on the threadpool instead of its worker loop, which is what lets
    the handler be a plain `def`."""
    pool: Any = None
    """The `_blocking.Slot` a blocking route runs through, filled by the app."""
    cancel_on_disconnect: bool = True
    """Cancel the handler if its client leaves, or its request times out,
    before it answers."""
    middleware: list[Any] = field(default_factory=list)
    """Middleware from the routers this route was included through, outermost
    first. Runs inside the app's own middleware."""
    auth: Any = _UNSET
    """Who may call it: the nearest `auth=` of the route, its routers and the
    app, None for public. Unresolved (`_auth.UNSET`) until the app adds it."""
    rate_limit: Any = None
    """Its own `RateLimit`, the nearest of the route's and its routers'; None
    for none. The app's applies on top, to every request."""
    tags: list[str] = field(default_factory=list)
    """OpenAPI tags from the routers it was included through, outermost first."""
    handlers: dict[type, Any] = field(default_factory=dict)
    """Exception handlers from its routers, the nearest router's winning."""
    recheck: float | None = None
    """For a socket: seconds between runs of its `auth=` while it is open."""
    asgi: Any = None
    """The `AsgiMount` this route serves, for one of `app.mount`'s routes:
    left out of the OpenAPI document, which cannot describe another app."""


#: Every `{name}` and `{*name}`, whatever it is called. Two routes conflict in
#: the radix tree when they are identical once the names are removed, so the
#: names carry no information for this comparison.
_ANY_PLACEHOLDER = re.compile(r"\{\*?[^{}]*\}")


def route_shape(path: str) -> str:
    """The path with parameter names replaced, for conflict detection.

    A catch-all and a plain parameter collapse to the same placeholder because
    the router refuses them at the same position too: `/f/{*rest}` and
    `/f/{name}` cannot both exist.
    """
    return _ANY_PLACEHOLDER.sub("{}", path)


def path_params(path: str) -> list[tuple[str, bool]]:
    """(name, is_wildcard) for each placeholder, in path order."""
    return [(name, star == "*") for star, name in _PLACEHOLDER.findall(path)]


def _annotations(fn: Callable[..., Any], extras: bool = False) -> dict[str, Any]:
    try:
        return typing.get_type_hints(fn, include_extras=extras)
    except Exception:  # noqa: BLE001 - a probe that raises must answer None, not propagate
        # A forward reference we cannot resolve should not break registration;
        # unannotated parameters fall back to str.
        return dict(getattr(fn, "__annotations__", {}))


def _metadata(annotation: Any) -> tuple:
    """The `Annotated[...]` metadata anywhere in an annotation, such as the
    `Field(ge=1)` in `Annotated[int, Field(ge=1)] | None`."""
    if typing.get_origin(annotation) is typing.Annotated:
        return annotation.__metadata__ + _metadata(typing.get_args(annotation)[0])
    return tuple(m for arg in typing.get_args(annotation) for m in _metadata(arg))


#: annotated_types class name -> the bound it sets, and the kinds it fits.
_BOUNDS = {"Ge": ("ge", "number"), "Gt": ("gt", "number"), "Le": ("le", "number"),
           "Lt": ("lt", "number"), "MinLen": ("min_length", "text"),
           "MaxLen": ("max_length", "text")}
_FITS = {"number": ("int", "float"), "text": ("str",)}


def _wraps_list(annotation: Any) -> bool:
    """Whether an `Annotated[...]` sits around a list, where its constraints
    would be about the list rather than each value."""
    if typing.get_origin(annotation) is typing.Annotated:
        inner, _ = _unwrap_optional(typing.get_args(annotation)[0])
        if typing.get_origin(inner) is list:
            return True
        return _wraps_list(typing.get_args(annotation)[0])
    return any(_wraps_list(arg) for arg in typing.get_args(annotation))


def _constraints(where: str, source: str, name: str, annotation: Any, kind: str,
                 choices: Any) -> tuple[dict | None, str | None]:
    """The bounds and description in a parameter's `Annotated[...]` metadata.

    Rust checks the bounds with the rest of coercion, for a URL and for a tool
    call's argument alike. Anything that would register and not be enforced
    is refused here instead: a handler declared `multiple_of=2` and handed 3
    is worse than one that never claimed it.
    """
    found = tuple(m for m in _metadata(annotation) if not isinstance(m, Header | Cookie))
    if not found:
        return None, None

    def refuse(what: str) -> TypeError:
        return TypeError(
            f"{where}: {source} parameter {name!r} has {what}, which a {source} parameter "
            f"cannot enforce. It takes ge, gt, le and lt on an int or float, and "
            f"min_length, max_length and pattern on a str, from Field(...) or "
            f"annotated_types; check anything else in the handler"
        )

    if _wraps_list(annotation):
        raise refuse("a constraint on the list itself (constrain the items: list[Annotated[...]])")
    bounds: dict[str, Any] = {}
    description = None
    for meta in found:
        items = [meta]
        if HAVE_PYDANTIC and type(meta).__name__ == "FieldInfo":
            from pydantic_core import PydanticUndefined

            if meta.default is not PydanticUndefined or meta.default_factory is not None:
                raise refuse("a default inside Field(...) (give it as the parameter's default)")
            if meta.alias is not None or meta.json_schema_extra is not None:
                raise refuse("an alias or json_schema_extra")
            description = meta.description or description
            items = list(meta.metadata)
        for item in items:
            label = type(item).__name__
            if label in _BOUNDS:
                key, fits = _BOUNDS[label]
                if kind not in _FITS[fits] or choices is not None:
                    raise refuse(f"{key}= on a {kind if choices is None else 'Literal or Enum'}")
                bounds[key] = getattr(item, key)
            elif label == "_PydanticGeneralMetadata" and set(vars(item)) == {"pattern"}:
                if kind != "str" or choices is not None:
                    raise refuse("pattern= on a value that is not a str")
                pattern = item.pattern
                from ._core import pattern_error

                problem = pattern_error(pattern) if isinstance(pattern, str) else "not a str"
                if problem is not None:
                    raise TypeError(f"{where}: pattern {pattern!r} for {name!r}: {problem}")
                bounds["pattern"] = pattern
            else:
                raise refuse(repr(item))
    return bounds or None, description


def _param_marker(where: str, name: str, default: Any, annotation: Any) -> tuple[Any, Any]:
    """(the `Header()` or `Cookie()` an argument declares, its real default).

    A marker is the parameter's default, carrying the real one inside it, or
    sits in `Annotated[...]`, with the real default given as the parameter's.
    """
    inside = [m for m in _metadata(annotation) if isinstance(m, Header | Cookie)]
    if isinstance(default, Header | Cookie):
        if inside:
            raise TypeError(f"{where}: {name!r} declares where it is read from twice")
        return default, default.default
    if len(inside) > 1:
        raise TypeError(f"{where}: {name!r} declares where it is read from twice")
    if inside:
        if inside[0].default is not _EMPTY:
            raise TypeError(
                f"{where}: {name!r} has a default inside {type(inside[0]).__name__}(...) in "
                f"Annotated; give it as the parameter's default instead"
            )
        return inside[0], default
    return None, default


def _kind(annotation: Any, where: str, name: str) -> tuple[str, tuple | None, Any] | None:
    """(kind, choices, enum class) for a parameter's base type, or None if the
    type is not one a path or query parameter can take.

    `Literal[...]` and `Enum` classes become a `str` or `int` parameter with
    a fixed set of values, which Rust checks with the rest of coercion; a
    validated `Enum` value is then turned into its member, which cannot fail.
    """
    kind = _SUPPORTED.get(annotation)
    if kind is not None:
        return kind, None, None
    if typing.get_origin(annotation) is typing.Literal:
        values, cls = typing.get_args(annotation), None
    elif isinstance(annotation, type) and issubclass(annotation, enum.Enum):
        values, cls = tuple(member.value for member in annotation), annotation
    else:
        return None
    # bool is an int to isinstance, and True would be compared as "True".
    if values and all(type(v) is str for v in values):
        return "str", values, cls
    if values and all(type(v) is int for v in values):
        return "int", values, cls
    raise TypeError(
        f"{where}: {name!r} is annotated {getattr(annotation, '__name__', annotation)!r}; "
        f"a Literal or Enum parameter needs values that are all strings or all integers"
    )


def check_answers(status: Any, responses: Any, where: str) -> dict[int, str]:
    """Validate a route's `status=` and `responses=` at the decorator."""
    if status is not None and (type(status) is not int or not 200 <= status <= 299):
        raise ValueError(f"{where}: status must be a 2xx status as an int, not {status!r}")
    if responses is None:
        return {}
    if not isinstance(responses, dict):
        raise TypeError(f"{where}: responses must be a dict of status to description")
    for code, why in responses.items():
        if type(code) is not int or not 300 <= code <= 599:
            raise ValueError(
                f"{where}: responses lists what else the route answers, as 3xx-5xx "
                f"statuses; {code!r} is not one (the success status is status=)"
            )
        if not isinstance(why, str):
            raise TypeError(f"{where}: responses[{code}] must be a description, not {why!r}")
    return dict(responses)


def bind_status(fn: Callable[..., Any], status: int) -> Callable[..., Any]:
    """Give a bare return value the route's `status=`. A `Reply` or `Response`
    already says what it answers, a stream has its own status, and a `File`'s
    is decided by the request."""

    async def handler(*args, **params):
        result = await fn(*args, **params)
        if isinstance(result, Reply | Response | SSE | File | StreamingResponse):
            return result
        return Reply(result, status=status)

    handler.__name__ = getattr(fn, "__name__", "handler")
    handler.__qualname__ = getattr(fn, "__qualname__", "handler")
    return handler


def bind_defaults(fn: Callable[..., Any], defaults: dict[str, Any]) -> Callable[..., Any]:
    """Supply the defaults that `Header(None)` and `Cookie("light")` carry.

    The handler's own default for such an argument is the marker, so an
    absent header left to Python would arrive as `Header(None)` itself.
    """

    async def handler(*args, **params):
        for name, value in defaults.items():
            params.setdefault(name, value)
        return await fn(*args, **params)

    handler.__name__ = getattr(fn, "__name__", "handler")
    handler.__qualname__ = getattr(fn, "__qualname__", "handler")
    return handler


def bind_enums(fn: Callable[..., Any], enums: dict[str, Any]) -> Callable[..., Any]:
    """Turn validated values into `Enum` members before the handler sees them.

    Over HTTP, Rust has checked the value is one of the members'; a tool call's
    arguments pass the same check first. So the lookup cannot fail.
    """

    async def handler(*args, **params):
        for name, cls in enums.items():
            value = params.get(name)
            if isinstance(value, list):
                params[name] = [cls(v) for v in value]
            elif value is not None and not isinstance(value, cls):
                params[name] = cls(value)
        return await fn(*args, **params)

    handler.__name__ = getattr(fn, "__name__", "handler")
    handler.__qualname__ = getattr(fn, "__qualname__", "handler")
    return handler


def _unwrap_list(annotation: Any) -> tuple[Any, bool]:
    """`list[int]` -> (int, True). A bare `list` is rejected: without an item
    type there is nothing to coerce to."""
    if typing.get_origin(annotation) is list:
        args = typing.get_args(annotation)
        if len(args) == 1:
            return args[0], True
    return annotation, False


def _unwrap_optional(annotation: Any) -> tuple[Any, bool]:
    """`int | None` -> (int, True). Anything else -> (annotation, False)."""
    origin = typing.get_origin(annotation)
    if origin is typing.Union or origin is types.UnionType:
        args = [a for a in typing.get_args(annotation) if a is not type(None)]
        if len(args) == 1:
            return args[0], True
    return annotation, False


def bind_body(fn: Callable[..., Any], name: str, model: Any) -> Callable[..., Any]:
    """Wrap a handler so its body argument is validated before it runs.

    Only routes that declare a body pay for this extra frame.
    """

    async def handler(request, **params):
        try:
            params[name] = model.model_validate_json(request.body)
        except ValidationError as exc:
            raise RequestValidationError(validation_body(exc)) from None
        return await fn(request, **params)

    handler.__name__ = getattr(fn, "__name__", "handler")
    handler.__qualname__ = getattr(fn, "__qualname__", "handler")
    return handler


def bind_form(fn: Callable[..., Any], name: str, model: Any, marker: Form) -> Callable[..., Any]:
    """Wrap a handler so a form body is parsed and validated into `model`.

    A field the model declares as a list collects every value of a repeated
    form field; any other field takes the first.
    """
    repeated = set()
    for field_name, info in model.model_fields.items():
        if typing.get_origin(info.annotation) is list:
            repeated.add(info.alias or field_name)

    async def handler(request, **params):
        form = request.form(max_parts=marker.max_parts)
        data = {key: form.getlist(key) if key in repeated else form[key] for key in form}
        try:
            params[name] = model.model_validate(data)
        except ValidationError as exc:
            raise RequestValidationError(validation_body(exc)) from None
        return await fn(request, **params)

    handler.__name__ = getattr(fn, "__name__", "handler")
    handler.__qualname__ = getattr(fn, "__qualname__", "handler")
    return handler


def bind_stream(fn: Callable[..., Any], name: str, marker: Any = None) -> Callable[..., Any]:
    async def handler(request, **params):
        if marker is not None:
            content_type = request.header("content-type")
            if not marker.accepts(content_type):
                # Before a byte of the body is read: the route said what it
                # takes, so no handler has to check it again.
                raise HTTPError(
                    415, f"This route takes {' or '.join(marker.media_types)}"
                )
        params[name] = request.stream()
        return await fn(request, **params)

    handler.__name__ = getattr(fn, "__name__", "handler")
    handler.__qualname__ = getattr(fn, "__qualname__", "handler")
    return handler


def _blocking_shim(fn: Callable[..., Any], slot: Any) -> Callable[..., Any]:
    """`fn` as an awaitable that runs on the threadpool.

    Wrapped before anything else, so body validation, dependency teardown,
    middleware and the MCP tool path all see an ordinary async callable and
    need to know nothing about this.
    """

    @functools.wraps(fn)
    async def blocking(*args: Any, **kwargs: Any) -> Any:
        return await slot.run(fn, *args, **kwargs)

    return blocking


def _build_target(
    fn: Callable[..., Any],
    body: Any,
    form: Any,
    stream: str | None,
    dependencies: dict,
    slot: Any = None,
    enums: dict[str, Any] | None = None,
    status: int | None = None,
    stream_types: Any = None,
    defaults: dict[str, Any] | None = None,
) -> Callable[..., Any]:
    """Layer body validation and dependency resolution around the handler.

    Dependencies resolve outside body validation, so a dependency that opens a
    resource still tears it down when the body turns out to be invalid.
    """
    target = fn if slot is None else _blocking_shim(fn, slot)
    if status is not None:
        target = bind_status(target, status)
    if enums:
        target = bind_enums(target, enums)
    if defaults:
        target = bind_defaults(target, defaults)
    if body is not None:
        target = bind_body(target, *body)
    elif form is not None:
        target = bind_form(target, *form)
    elif stream is not None:
        target = bind_stream(target, stream, stream_types)
    return target if not dependencies else bind_dependencies(target, dependencies)


def build_route(
    fn: Callable[..., Any],
    method: str,
    path: str,
    websocket: bool = False,
    tool: bool = False,
    cancel_on_disconnect: bool = True,
    blocking: bool = False,
    status: int | None = None,
    responses: dict[int, str] | None = None,
) -> RouteInfo:
    where = f"{'WEBSOCKET' if websocket else method} {path} -> {getattr(fn, '__qualname__', fn)}"
    responses = check_answers(status, responses, where)

    coroutine = inspect.iscoroutinefunction(fn)
    if blocking and websocket:
        raise TypeError(
            f"{where}: a WebSocket handler cannot be blocking. It holds an open "
            f"socket for its whole life, so a thread would be held for that long "
            f"too; do the blocking part with `blocking=True` on a route, or off "
            f"the socket entirely"
        )
    if blocking and coroutine:
        raise TypeError(
            f"{where}: blocking=True is for a `def` handler. This one is "
            f"`async def`, which already runs on the worker loop — if it calls "
            f"something that blocks, move that call off the loop rather than "
            f"the whole handler"
        )
    if not blocking and not coroutine:
        # The message names the fix, because this is the error a blocking
        # handler produces and "must be async def" sends people to rewrite it
        # as `async def` — which runs it on the loop and makes it worse.
        raise TypeError(
            f"{where}: handlers must be `async def`. If this one blocks — a "
            f"sync database driver, requests, boto3 — declare the route "
            f"`blocking=True` and it runs on Oxbrook's threadpool instead of "
            f"stalling a worker loop"
        )

    stripped = _PLACEHOLDER.sub("", path)
    if "{" in stripped or "}" in stripped:
        raise ValueError(
            f"{where}: malformed path parameter. Use {{name}} or {{*name}}, "
            f"with a name like a Python identifier"
        )

    declared = path_params(path)
    names = [name for name, _ in declared]
    if len(set(names)) != len(names):
        raise ValueError(f"{where}: duplicate path parameter name")

    positional = [
        p
        for p in inspect.signature(fn).parameters.values()
        if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)
    ]
    if not positional:
        raise TypeError(f"{where}: handler must accept the request as its first argument")

    if websocket:
        if len(positional) < 2:
            raise TypeError(
                f"{where}: a websocket handler takes the request and the socket, "
                f"as `async def {getattr(fn, '__name__', 'handler')}(request, ws, ...)`"
            )
        accepted = {p.name: p for p in positional[2:]}
    else:
        accepted = {p.name: p for p in positional[1:]}
    hints = _annotations(fn)
    extras = _annotations(fn, extras=True)

    missing = [n for n in names if n not in accepted]
    if missing:
        raise TypeError(
            f"{where}: path declares {', '.join(repr(n) for n in missing)} "
            f"but the handler does not accept "
            f"{'them' if len(missing) > 1 else 'it'}"
        )

    params: list[ParamInfo] = []
    for name, is_wildcard in declared:
        marker, _ = _param_marker(where, name, accepted[name].default, extras.get(name))
        if marker is not None:
            raise TypeError(
                f"{where}: {name!r} is in the path, so it cannot also be read from a "
                f"{marker.source}; rename one of them"
            )
        annotation = hints.get(name, str)
        if is_wildcard and annotation is not str:
            raise TypeError(
                f"{where}: wildcard parameter {name!r} captures the rest of the "
                f"path and must be annotated `str`"
            )
        found = _kind(annotation, where, name)
        if found is None:
            raise TypeError(
                f"{where}: path parameter {name!r} is annotated "
                f"{getattr(annotation, '__name__', annotation)!r}, which is not "
                f"supported. Use one of: {', '.join(t.__name__ for t in _SUPPORTED)}, "
                f"a Literal or an Enum"
            )
        kind, choices, cls = found
        bounds, description = _constraints(where, "path", name, extras.get(name), kind, choices)
        params.append(
            ParamInfo(name, kind, "path", "required", annotation=annotation,
                      choices=choices, enum=cls, bounds=bounds, description=description)
        )

    # Anything left is a query parameter, the body if it is a pydantic model,
    # or a dependency if its default says so.
    body: tuple[str, Any] | None = None
    form: tuple[str, Any, Form] | None = None
    stream: str | None = None
    stream_types: Stream | None = None
    dependencies: dict[str, Depends] = {}
    for name, param in accepted.items():
        if name in set(names):
            continue

        if isinstance(param.default, Depends):
            dependencies[name] = param.default
            continue
        annotation = hints.get(name, _EMPTY)
        marker, default = _param_marker(where, name, param.default, extras.get(name))
        if marker is not None and (annotation is BodyStream or is_model(annotation)):
            raise TypeError(
                f"{where}: {name!r} is read from a {marker.source}, so it takes a value "
                f"such as str or int, not a body"
            )

        if annotation is BodyStream:
            if websocket:
                raise TypeError(f"{where}: a websocket handler has no request body")
            if stream is not None or form is not None or body is not None:
                raise TypeError(
                    f"{where}: handler declares more than one body; a request has one"
                )
            stream = name
            if isinstance(param.default, Stream):
                stream_types = param.default
            elif param.default is not _EMPTY:
                raise TypeError(
                    f"{where}: {name!r} is a BodyStream, whose only default is a "
                    f"Stream(...) naming its media types"
                )
            continue

        if isinstance(param.default, Stream):
            raise TypeError(
                f"{where}: Stream(...) declares a streamed body, so {name!r} must be "
                f"annotated BodyStream"
            )

        if isinstance(param.default, Form):
            if not is_model(annotation):
                raise TypeError(
                    f"{where}: {name!r} is bound from a form, so it must be annotated "
                    f"with a pydantic model. For the raw fields, call request.form()"
                )
            if websocket:
                raise TypeError(f"{where}: a websocket handler has no form body")
            if form is not None or body is not None or stream is not None:
                raise TypeError(
                    f"{where}: handler declares more than one body; a request has one"
                )
            form = (name, annotation, param.default)
            continue

        if is_model(annotation):
            if websocket:
                raise TypeError(
                    f"{where}: a websocket handler has no request body; "
                    f"read messages from the socket instead"
                )
            if form is not None or stream is not None:
                raise TypeError(
                    f"{where}: handler declares more than one body; a request has one"
                )
            if body is not None:
                raise TypeError(
                    f"{where}: handler declares two body models, "
                    f"{body[0]!r} and {name!r}. Only one is allowed"
                )
            body = (name, annotation)
            continue

        source = "query" if marker is None else marker.source
        if annotation is _EMPTY:
            raise TypeError(
                f"{where}: {source} parameter {name!r} needs a type annotation. "
                f"Use one of: {', '.join(t.__name__ for t in _SUPPORTED)}"
            )

        base, optional = _unwrap_optional(annotation)
        base, repeated = _unwrap_list(base)
        found = _kind(base, where, name)
        if found is None:
            extra = (
                ", or a pydantic BaseModel to bind the request body"
                if HAVE_PYDANTIC
                else ""
            )
            raise TypeError(
                f"{where}: {name!r} is annotated "
                f"{getattr(base, '__name__', base)!r}, which is not supported as a "
                f"{source} parameter. Use one of: "
                f"{', '.join(t.__name__ for t in _SUPPORTED)}, a Literal, an Enum{extra}"
            )
        kind, choices, cls = found
        bounds, description = _constraints(where, source, name, extras.get(name), kind, choices)
        key = None
        if marker is not None:
            key = wire_name(marker, name)
            if source == "header" and key in REFUSED_HEADERS:
                raise TypeError(
                    f"{where}: {name!r} reads the {key!r} header, which a Header() "
                    f"parameter cannot: {REFUSED_HEADERS[key]}"
                )
            if not _TOKEN.match(key):
                raise TypeError(
                    f"{where}: {name!r} reads {source} {key!r}, which is not a valid "
                    f"{source} name; give one with alias="
                )
            if source == "cookie" and repeated:
                raise TypeError(
                    f"{where}: cookie parameter {name!r} is a list, but a cookie has one "
                    f"value"
                )
            clash = next((p.name for p in params if p.source == source and p.wire == key), None)
            if clash is not None:
                raise TypeError(
                    f"{where}: {clash!r} and {name!r} both read {source} {key!r}"
                )

        if default is not _EMPTY:
            # Leave it out of the kwargs and let Python apply the default.
            presence = "omit"
        elif optional:
            presence = "null"
        else:
            presence = "required"

        params.append(
            ParamInfo(
                name,
                kind,
                source,
                presence,
                annotation=base,
                default=None if default is _EMPTY else default,
                optional=optional,
                repeated=repeated,
                choices=choices,
                enum=cls,
                bounds=bounds,
                description=description,
                key=key,
            )
        )

    if tool and stream is not None:
        raise TypeError(
            f"{where}: a route that reads a streamed body cannot be an agent tool; tool "
            f"arguments arrive as JSON. Use a pydantic body for a tool=True route"
        )
    if tool and form is not None and has_files(form[1]):
        raise TypeError(
            f"{where}: a form with files cannot be an agent tool; tool arguments arrive "
            f"as JSON. Take the file's content in a pydantic body for a tool=True route"
        )

    response_model = hints.get("return")
    returns_none = "return" in hints and response_model in (None, type(None))
    if not is_model(response_model):
        response_model = None

    doc = inspect.getdoc(fn) or ""
    summary, _, description = doc.partition("\n\n")
    # Defaults given inside a marker, `Header(None)`, which Python cannot apply.
    carried = {
        p.name: p.default for p in params
        if p.presence == "omit" and isinstance(accepted[p.name].default, Header | Cookie)
    }

    # One slot per blocking route; the app it is registered on fills it.
    slot = _blocking.Slot() if blocking else None

    return RouteInfo(
        method=method,
        path=path,
        fn=fn,
        target=_build_target(fn, body, form, stream, dependencies, slot,
                             {p.name: p.enum for p in params if p.enum is not None}, status,
                             stream_types, carried),
        params=params,
        body=body,
        form=None if form is None else form[:2],
        stream=stream,
        stream_types=stream_types,
        dependencies=dependencies,
        response_model=response_model,
        status=status,
        responses=responses,
        returns_none=returns_none,
        summary=summary.strip().replace("\n", " "),
        description=description.strip(),
        websocket=websocket,
        tool=tool,
        blocking=blocking,
        pool=slot,
        cancel_on_disconnect=bool(cancel_on_disconnect),
    )
