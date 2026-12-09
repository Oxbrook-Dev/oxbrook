"""Serving an ASGI application under a prefix: `app.mount("/legacy", asgi_app)`.

The mounted app is reached through ordinary routes, one per method on the
prefix and everything under it, whose handler runs the app's callable with a
scope built from the request. Being routes is the point: authentication, rate
limits, middleware, CORS, compression, metrics and request timeouts apply to
a mounted app exactly as to a handler, and a request the app answers is
counted and logged like any other.

What the app sends becomes the reply a handler would return. A response whose
whole body arrives in one message, as most do, is sent as a `Response`; one
sent in several is streamed with `StreamingResponse`'s backpressure and its
rule that a failure after the status has gone out cuts the connection. The
request body is a `BodyStream`, so `max_body` and the read timeout bound it
as it arrives.

A WebSocket request under the prefix goes to the app too, through a socket
route beside each GET that the server hands an upgrade to. The app decides
before the handshake, as ASGI expects: the route's gate runs the app until it
accepts, closes or answers with an HTTP response, and only an accept becomes
the `101`, with the subprotocol and headers the app chose. The gate and the
socket handler run on one loop, so the app's call carries on from one to the
other, found under the handoff key the gate leaves.

The lifespan protocol runs once per worker loop, as `worker_lifespan` does.
Each loop's startup builds what that loop's requests use, and the state the
app sets there reaches those requests' scopes, so a pool made in a lifespan
is never shared across loops. An app that does not speak the protocol, such
as Django's, is served without it.
"""

import asyncio
import collections
import inspect
import logging
import secrets
from typing import Any
from urllib.parse import unquote

from ._auth import HANDOFF
from ._bodies import BodyStream
from ._errors import PROBLEM, HTTPError, problem
from ._response import Response, StreamingResponse
from .auth import principal

log = logging.getLogger("oxbrook.asgi")

#: The ASGI version and the HTTP spec version this server implements. 2.4 is
#: the one whose `send` raises `OSError` once the client has gone, which lets
#: an app stop producing a body nobody will read.
ASGI = {"version": "3.0", "spec_version": "2.4"}

#: The methods a mounted app is offered. `HEAD` reaches it through `GET`'s
#: route, which the server tries for a `HEAD` that matches nothing, with the
#: method left as `HEAD`.
METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")

#: Connection-level headers belong to the connection Oxbrook manages, not to
#: the app's response: HTTP/2 forbids them outright.
_HOP = frozenset({
    "connection", "keep-alive", "proxy-connection", "transfer-encoding", "upgrade",
    "te", "trailer",
})

_DISCONNECT = {"type": "http.disconnect"}

#: Seconds an accepted socket's app call waits for its handler, which is queued
#: as the gate answers; only a socket the server could not queue gets this old.
SOCKET_TTL = 30.0

#: How long to wait before retrying a message the socket had no room for.
_FULL_RETRY = 0.005

#: Seconds an app whose client left mid-body has to end on its own, once its
#: next `send` has raised, before it is cancelled. An app written for ASGI
#: cleans up on that error; cancelling at once would deny it the chance.
CLOSE_GRACE = 1.0


class ClientDisconnected(OSError):
    """Raised by `send` once the client has gone, as ASGI 2.4 specifies."""


def check_app(app: Any, prefix: str) -> Any:
    """Refuse anything that is not an ASGI 3 callable, here rather than on the
    first request."""
    call = app if inspect.isfunction(app) or inspect.ismethod(app) else type(app).__call__
    if not callable(app) or not inspect.iscoroutinefunction(call):
        raise TypeError(
            f"mount({prefix!r}) needs an ASGI 3 application: an `async def app(scope, "
            f"receive, send)` or an object whose `__call__` is one, got "
            f"{type(app).__name__}. An ASGI 2 application can be adapted with "
            f"asgiref.compatibility.guarantee_single_callable"
        )
    return app


def check_mount_prefix(prefix: str) -> str:
    """`"/"` for everything, or a prefix like a router's."""
    from ._routers import check_prefix

    if prefix != "/":
        if not prefix:
            raise ValueError("mount() needs a prefix, such as '/legacy', or '/' for all")
        check_prefix(prefix)
    return prefix


def _text(value: bytes) -> str:
    """A header value as the str the responder takes. UTF-8 when it decodes,
    which round-trips exactly; latin-1 otherwise, which at least keeps it."""
    try:
        return value.decode()
    except UnicodeDecodeError:
        return value.decode("latin-1")


class AsgiMount:
    """One mounted application: its prefix, and its lifespan on each loop."""

    def __init__(self, prefix: str, app: Any) -> None:
        self.prefix = prefix
        self.app = check_app(app, prefix)
        #: The lifespan running on each worker loop, keyed by the loop. Written
        #: by each loop's own thread for its own key.
        self._loops: dict[asyncio.AbstractEventLoop, _Lifespan] = {}
        #: Accepted sockets waiting for their handler, by handoff key.
        self._sockets: dict[str, _Socket] = {}

    def patterns(self) -> list[str]:
        """The paths routed to the app: the prefix and everything under it."""
        if self.prefix == "/":
            return ["/", "/{*_asgi_path}"]
        return [self.prefix, f"{self.prefix}/", f"{self.prefix}/{{*_asgi_path}}"]

    def routes(self) -> list[Any]:
        """One route per method and pattern, marked as this mount's. Their
        `auth`, rate limit and middleware are the caller's to set."""
        from ._middleware import make_gate
        from ._routing import build_route

        whole, under = self.handlers()
        socket_whole, socket_under = self.socket_handlers()
        routes = []
        for method in METHODS:
            for pattern in self.patterns():
                route = build_route(under if "{" in pattern else whole, method, pattern)
                route.asgi = self
                routes.append(route)
        # Sockets after HTTP: the server links each to the GET on its path.
        for pattern in self.patterns():
            route = build_route(socket_under if "{" in pattern else socket_whole,
                                "WEBSOCKET", pattern, websocket=True)
            route.asgi = self
            route.authorizer = make_gate(self.connect)
            routes.append(route)
        return routes

    def socket_handlers(self) -> tuple[Any, Any]:
        """`handlers`, for the socket routes."""
        mount = self

        async def asgi_socket(request, ws):
            return await mount.serve_socket(request, ws)

        async def asgi_socket_path(request, ws, _asgi_path: str):
            return await mount.serve_socket(request, ws)

        asgi_socket.__qualname__ = asgi_socket_path.__qualname__ = f"mount {self.prefix}"
        return asgi_socket, asgi_socket_path

    def handlers(self) -> tuple[Any, Any]:
        """(for a pattern without the catch-all, for one with it). Two because
        a handler must take exactly the path parameters its pattern has."""
        mount = self

        async def asgi_app(request, body: BodyStream):
            return await mount.handle(request, body)

        async def asgi_app_path(request, _asgi_path: str, body: BodyStream):
            return await mount.handle(request, body)

        name = f"mount {self.prefix}"
        asgi_app.__qualname__ = asgi_app_path.__qualname__ = name
        asgi_app.__module__ = asgi_app_path.__module__ = getattr(
            self.app, "__module__", None) or type(self.app).__module__
        return asgi_app, asgi_app_path

    # ---- lifespan -------------------------------------------------------------

    async def start(self) -> None:
        """Run the app's startup on the calling worker loop."""
        lifespan = _Lifespan(self)
        await lifespan.start()
        self._loops[asyncio.get_running_loop()] = lifespan

    async def stop(self) -> None:
        """Run its shutdown on the calling worker loop."""
        lifespan = self._loops.pop(asyncio.get_running_loop(), None)
        if lifespan is not None:
            await lifespan.stop()

    # ---- sockets --------------------------------------------------------------

    async def connect(self, request: Any) -> Any:
        """The socket route's gate: run the app until it accepts or refuses."""
        return await _connect(self, request)

    async def serve_socket(self, request: Any, ws: Any) -> None:
        """The socket route's handler: bridge the accepted socket and the app."""
        await _serve_socket(self, request, ws)

    def _abandon(self, key: str) -> None:
        sock = self._sockets.pop(key, None)
        if sock is not None:
            sock.closed = True
            sock.task.cancel()

    # ---- requests -------------------------------------------------------------

    def scope(self, request: Any, socket: bool = False) -> dict:
        """The HTTP or WebSocket scope for one request.

        `path` is the whole path and `root_path` the prefix, the convention
        Starlette, Django and uvicorn share: an app finds its own route by
        removing `root_path` from `path`, and builds its URLs with it in front.
        """
        raw = request.path
        secure = getattr(request.app, "_serving_tls", False)
        scope = {
            "type": "websocket" if socket else "http",
            "asgi": ASGI,
            "http_version": request._http_version,
            "method": request.method,
            "scheme": ("wss" if secure else "ws") if socket else ("https" if secure else "http"),
            "path": unquote(raw),
            "raw_path": raw.encode("latin-1"),
            "query_string": (request.query or "").encode("latin-1"),
            "root_path": "" if self.prefix == "/" else self.prefix,
            "headers": request._header_list(),
            # The port is not known past the trusted proxies, and nothing
            # reads it but a log line; 0 says so rather than inventing one.
            "client": None if request.client is None else (request.client, 0),
            "server": None,
            "extensions": {},
        }
        if socket:
            del scope["method"]
            offered = request.header("sec-websocket-protocol") or ""
            scope["subprotocols"] = [p.strip() for p in offered.split(",") if p.strip()]
            # Refusing with an HTTP response of the app's own is supported.
            scope["extensions"] = {"websocket.http.response": {}}
        # Who the mount's `auth=` found, under the key Starlette's
        # `request.user` and Django Channels read. Absent for nobody, as
        # Starlette leaves it without its own authentication middleware.
        found = principal(request)
        if found is not None:
            scope["user"] = found
        lifespan = self._loops.get(asyncio.get_running_loop())
        if lifespan is not None and lifespan.supported:
            # A shallow copy per request, as the specification asks: a request
            # may add to its own and must not add to the next one's.
            scope["state"] = dict(lifespan.state)
        return scope

    async def handle(self, request: Any, body: BodyStream) -> Any:
        """Run the app for one request; return what a handler would."""
        exchange = _Exchange(body)
        task = asyncio.get_running_loop().create_task(
            self.app(self.scope(request), exchange.receive, exchange.send)
        )
        exchange.attach(task)
        try:
            status, raw_headers = await exchange.started()
            whole = await exchange.whole()
        except BaseException:
            # Cancelled because the client left or the request timed out, or
            # the app failed before answering: either way it is finished.
            exchange.close()
            task.cancel()
            raise

        content_type, headers = self._headers(raw_headers, request.method, whole is None)
        if whole is not None:
            exchange.close()
            if not task.done():
                # Still running after its last message: a Starlette background
                # task, most likely. It runs after the response is out and
                # keeps the slot until it ends, like `after_response` work.
                request.after_response(exchange.finish)
            else:
                exchange.collect()
            return Response(whole, status, content_type, headers)
        request.after_response(exchange.finish)
        return StreamingResponse(exchange, status, content_type, headers)

    def _headers(
        self, raw: Any, method: str, streamed: bool
    ) -> tuple[str, dict[str, Any]]:
        """(content type, other headers) from the app's header list.

        An empty content type is sent as none, for the replies that have none.
        `Content-Length` is the server's to write for a whole body, since it
        knows the length; it is kept on a stream, where it is the only way to
        send a body without chunked encoding, and on a `HEAD`, where it says
        what the `GET` would send.
        """
        content_type = ""
        headers: dict[str, Any] = {}
        for name, value in raw:
            name = _text(bytes(name)).lower()
            value = _text(bytes(value))
            if name == "content-type" and not content_type:
                content_type = value
                continue
            if name in _HOP:
                continue
            if name == "content-length" and not streamed and method != "HEAD":
                continue
            existing = headers.get(name)
            if existing is None:
                headers[name] = value
            elif isinstance(existing, list):
                existing.append(value)
            else:
                headers[name] = [existing, value]
        return content_type, headers


class _Exchange:
    """One request's `receive` and `send`, and the body iterator the reply
    streams from. Lives on one worker loop, so nothing here locks."""

    def __init__(self, body: BodyStream) -> None:
        self._body = body
        self._body_done = False
        self._reading = asyncio.Lock()
        self.task: asyncio.Task | None = None
        #: An error reading the request body, raised as the handler's own when
        #: the app had not answered: a 413 stays a 413.
        self.body_error: HTTPError | None = None
        self._start: tuple[int, Any] | None = None
        self._chunks: collections.deque[bytes] = collections.deque()
        self._complete = False
        #: The response is over, or the client has gone: `receive` answers
        #: `http.disconnect` and `send` raises from here on.
        self._closed = False
        self._gone = asyncio.Event()
        #: Something the handler or the reply waits on has changed.
        self._changed = asyncio.Event()
        #: The reply has taken what `send` buffered.
        self._room = asyncio.Event()
        #: The app's exception has already been raised where it is logged.
        self._reported = False

    def attach(self, task: asyncio.Task) -> None:
        self.task = task
        task.add_done_callback(lambda _: self._changed.set())

    async def _wait(self) -> None:
        # Cleared and awaited with nothing in between, so no `set` is lost:
        # every other coroutine runs only once this one is suspended.
        self._changed.clear()
        await self._changed.wait()

    # ---- the app's side -------------------------------------------------------

    async def receive(self) -> dict:
        if self._closed:
            return _DISCONNECT
        if not self._body_done:
            async with self._reading:
                if not self._body_done and not self._closed:
                    try:
                        chunk = await self._body.__anext__()
                    except StopAsyncIteration:
                        self._body_done = True
                        return {"type": "http.request", "body": b"", "more_body": False}
                    except HTTPError as exc:
                        # Too large, too slow, or cut short: to the app, the
                        # client has gone, which is what an app is written to
                        # handle. The status is the handler's to send.
                        self.body_error = exc
                        self._body_done = True
                        return _DISCONNECT
                    return {"type": "http.request", "body": chunk, "more_body": True}
        # The body is read: the next thing that can happen is the end.
        await self._gone.wait()
        return _DISCONNECT

    async def send(self, message: dict) -> None:
        if self._closed:
            raise ClientDisconnected("the client has gone")
        kind = message["type"]
        if kind == "http.response.start":
            if self._start is not None:
                raise RuntimeError("http.response.start was sent twice")
            self._start = (message["status"], message.get("headers") or ())
            self._changed.set()
        elif kind == "http.response.body":
            if self._start is None:
                raise RuntimeError("http.response.body was sent before http.response.start")
            if self._complete:
                raise RuntimeError("http.response.body was sent after the response ended")
            chunk = message.get("body", b"")
            more = message.get("more_body", False)
            if chunk:
                self._chunks.append(bytes(chunk))
            if not more:
                self._complete = True
            self._changed.set()
            # Backpressure: the app's next chunk waits until this one is taken,
            # and the reply takes one only when the connection has room for it.
            while more and self._chunks and not self._closed:
                self._room.clear()
                await self._room.wait()
            if more and self._closed:
                raise ClientDisconnected("the client has gone")
        else:
            raise RuntimeError(f"unexpected ASGI message {kind!r} for an HTTP request")

    # ---- the handler's side ---------------------------------------------------

    def _failure(self) -> BaseException:
        """Why the app ended without a complete response."""
        task = self.task
        if task.cancelled():
            return asyncio.CancelledError()
        exc = task.exception()
        if self.body_error is not None:
            return self.body_error
        if exc is not None:
            return exc
        return RuntimeError("the ASGI application returned without completing its response")

    async def started(self) -> tuple[int, Any]:
        """(status, headers) once the app sends them; raises its failure if it
        ends first."""
        while self._start is None:
            if self.task.done():
                self._reported = True
                raise self._failure()
            await self._wait()
        status, headers = self._start
        return status, headers

    async def whole(self) -> bytes | None:
        """The whole body if the app sent it in its first body message, as an
        app with the response in hand does; None for one it streams."""
        while not self._chunks and not self._complete and not self.task.done():
            await self._wait()
        if self._complete:
            return b"".join(self._chunks)
        return None

    def __aiter__(self) -> "_Exchange":
        return self

    async def __anext__(self) -> bytes:
        while True:
            if self._chunks:
                chunk = self._chunks.popleft()
                self._room.set()
                return chunk
            if self._complete:
                raise StopAsyncIteration
            if self.task.done():
                self._reported = True
                raise self._failure()
            await self._wait()

    async def aclose(self) -> None:
        """Called by the reply when it ends, complete or not."""
        self.close()

    def close(self) -> None:
        self._closed = True
        self._gone.set()
        self._room.set()
        self._changed.set()

    async def finish(self) -> None:
        """After the response: let a finished app's remaining work end, stop one
        whose client left mid-body, and log a failure nothing else did."""
        self.close()
        task = self.task
        if not task.done():
            if not self._complete:
                await asyncio.wait({task}, timeout=CLOSE_GRACE)
                if not task.done():
                    task.cancel()
            await asyncio.wait({task})
        self.collect()

    def collect(self) -> None:
        task = self.task
        if task.cancelled():
            return
        exc = task.exception()
        if exc is None or self._reported or isinstance(exc, ClientDisconnected):
            return
        log.error("mounted ASGI application raised after its response", exc_info=exc)


class _Lifespan:
    """The lifespan protocol for one app on one loop."""

    def __init__(self, mount: AsgiMount) -> None:
        self.mount = mount
        self.state: dict = {}
        self.supported = True
        self._events: asyncio.Queue = asyncio.Queue()
        self._replies: asyncio.Queue = asyncio.Queue()
        self._task: asyncio.Task | None = None

    async def _send(self, message: dict) -> None:
        await self._replies.put(message)

    async def _reply(self) -> dict | None:
        """The app's next message, or None if it ended without one."""
        getter = asyncio.ensure_future(self._replies.get())
        done, _ = await asyncio.wait({getter, self._task}, return_when=asyncio.FIRST_COMPLETED)
        if getter in done:
            return getter.result()
        getter.cancel()
        return None

    async def start(self) -> None:
        scope = {"type": "lifespan", "asgi": {"version": "3.0", "spec_version": "2.0"},
                 "state": self.state}
        self._task = asyncio.get_running_loop().create_task(
            self.mount.app(scope, self._events.get, self._send)
        )
        await self._events.put({"type": "lifespan.startup"})
        reply = await self._reply()
        if reply is None:
            # Raising, or returning, instead of answering is how an app says it
            # does not speak the protocol: Django raises for any scope that is
            # not HTTP. It is served without one, as the specification asks.
            self.supported = False
            exc = None if self._task.cancelled() else self._task.exception()
            log.info(
                "the ASGI application mounted at %s does not support the lifespan "
                "protocol%s; serving it without one",
                self.mount.prefix,
                "" if exc is None else f" ({type(exc).__name__}: {exc})",
            )
            return
        if reply["type"] == "lifespan.startup.failed":
            await self._settle()
            raise RuntimeError(
                f"the ASGI application mounted at {self.mount.prefix} failed to start"
                + (f": {reply['message']}" if reply.get("message") else "")
            )
        if reply["type"] != "lifespan.startup.complete":
            await self._settle()
            raise RuntimeError(
                f"the ASGI application mounted at {self.mount.prefix} answered startup "
                f"with {reply['type']!r}"
            )

    async def stop(self) -> None:
        if not self.supported or self._task.done():
            return
        await self._events.put({"type": "lifespan.shutdown"})
        reply = await self._reply()
        if reply is not None and reply["type"] == "lifespan.shutdown.failed":
            log.error(
                "the ASGI application mounted at %s failed to shut down%s",
                self.mount.prefix,
                f": {reply['message']}" if reply.get("message") else "",
            )
        await self._settle()

    async def _settle(self) -> None:
        """Let the lifespan call return, which it does once it has answered;
        cancel one that does not, rather than hold up the server's exit."""
        task = self._task
        if not task.done():
            await asyncio.wait({task}, timeout=5)
            if not task.done():
                task.cancel()
                await asyncio.wait({task})
        if not task.cancelled() and task.exception() is not None:
            log.error(
                "the ASGI application mounted at %s raised in its lifespan",
                self.mount.prefix,
                exc_info=task.exception(),
            )


# ---- WebSockets ------------------------------------------------------------------


class _Socket:
    """One WebSocket's `receive` and `send`, from the handshake to the close.

    Made by the gate, which runs the app until it decides, and handed to the
    socket handler on the same loop, which bridges frames both ways.
    """

    def __init__(self) -> None:
        self.task: asyncio.Task | None = None
        self.inbox: asyncio.Queue = asyncio.Queue()
        #: The app's decision: an accept, a close, or a whole denial response.
        self.decided: asyncio.Future = asyncio.get_running_loop().create_future()
        self._denial: list | None = None
        self.accepted = False
        self.closed = False
        self.ws: Any = None
        self.attached = asyncio.Event()
        self.expiry: asyncio.TimerHandle | None = None

    async def receive(self) -> dict:
        return await self.inbox.get()

    async def send(self, message: dict) -> None:
        kind = message["type"]
        if not self.decided.done():
            if kind in ("websocket.accept", "websocket.close"):
                self.accepted = kind == "websocket.accept"
                self.decided.set_result(message)
                return
            if kind == "websocket.http.response.start":
                self._denial = [message["status"], message.get("headers") or (), []]
                return
            if kind == "websocket.http.response.body" and self._denial is not None:
                self._denial[2].append(bytes(message.get("body", b"")))
                if not message.get("more_body", False):
                    self.decided.set_result(message)
                return
            raise RuntimeError(f"{kind!r} was sent before the socket was accepted")
        if not self.accepted:
            raise RuntimeError(f"{kind!r} was sent on a socket that was not accepted")
        if kind not in ("websocket.send", "websocket.close"):
            raise RuntimeError(f"unexpected ASGI message {kind!r} on an open socket")
        await self.attached.wait()
        if self.closed or self.ws.closed:
            raise ClientDisconnected("the socket is closed")
        if kind == "websocket.close":
            self.closed = True
            await self.ws.close(message.get("code", 1000), message.get("reason") or "")
            return
        data, text = message.get("bytes"), message.get("text")
        core = self.ws._core
        while True:
            sent = core.send_bytes(bytes(data)) if data is not None else core.send_text(text)
            if sent:
                return
            if self.ws.closed:
                raise ClientDisconnected("the socket is closed")
            # Full: wait for room rather than drop, which is the backpressure.
            await asyncio.sleep(_FULL_RETRY)

    def denial(self) -> tuple[int, Any, bytes]:
        status, headers, body = self._denial
        return status, headers, b"".join(body)


def _collected(task: asyncio.Task) -> None:
    """Log a socket app's failure that nothing awaited."""
    if not task.cancelled() and task.exception() is not None \
            and not isinstance(task.exception(), ClientDisconnected):
        log.error("mounted ASGI application raised on a websocket", exc_info=task.exception())


async def _connect(mount: AsgiMount, request: Any) -> Any:
    loop = asyncio.get_running_loop()
    sock = _Socket()
    sock.inbox.put_nowait({"type": "websocket.connect"})
    task = loop.create_task(mount.app(mount.scope(request, socket=True),
                                      sock.receive, sock.send))
    sock.task = task
    try:
        await asyncio.wait({sock.decided, task}, return_when=asyncio.FIRST_COMPLETED)
    except BaseException:
        task.cancel()
        raise
    if not sock.decided.done():
        # Ended without deciding: a failure is the app's 500, and returning
        # is a refusal, as ASGI defines it.
        if not task.cancelled() and task.exception() is not None:
            raise task.exception()
        return Response(problem(403), status=403, content_type=PROBLEM)
    if not sock.accepted:
        sock.closed = True
        sock.inbox.put_nowait({"type": "websocket.disconnect", "code": 1006})
        task.add_done_callback(_collected)
        if sock._denial is not None:
            status, raw, body = sock.denial()
            content_type, headers = mount._headers(raw, "GET", False)
            return Response(body, status, content_type, headers)
        return Response(problem(403), status=403, content_type=PROBLEM)

    accept = sock.decided.result()
    headers: dict[str, Any] = {}
    for name, value in accept.get("headers") or ():
        name = _text(bytes(name)).lower()
        if name in _HOP or name.startswith("sec-websocket-"):
            continue
        value = _text(bytes(value))
        existing = headers.get(name)
        if existing is None:
            headers[name] = value
        elif isinstance(existing, list):
            existing.append(value)
        else:
            headers[name] = [existing, value]
    if accept.get("subprotocol"):
        headers["sec-websocket-protocol"] = accept["subprotocol"]
    key = secrets.token_urlsafe(16)
    mount._sockets[key] = sock
    sock.expiry = loop.call_later(SOCKET_TTL, mount._abandon, key)
    headers[HANDOFF] = key
    return Response(b"", status=101, content_type="text/plain", headers=headers)


async def _serve_socket(mount: AsgiMount, request: Any, ws: Any) -> None:
    key = request._handoff
    sock = mount._sockets.pop(key, None) if key else None
    if sock is None:
        # Only a socket that waited longer than SOCKET_TTL gets here.
        await ws.close(1011, "the application is gone")
        return
    sock.expiry.cancel()
    sock.ws = ws
    sock.attached.set()
    task = sock.task

    async def read() -> None:
        while True:
            message = await ws.receive()
            if message is None:
                break
            if isinstance(message, bytes):
                sock.inbox.put_nowait({"type": "websocket.receive", "bytes": message})
            else:
                sock.inbox.put_nowait({"type": "websocket.receive", "text": message})
        sock.closed = True
        # The peer's close code is not known here; 1005 is the code for none.
        sock.inbox.put_nowait({"type": "websocket.disconnect", "code": 1005})

    reader = asyncio.get_running_loop().create_task(read())
    try:
        await asyncio.wait({task, reader}, return_when=asyncio.FIRST_COMPLETED)
        if not task.done():
            # The client closed: the app has been told, and has a moment.
            await asyncio.wait({task}, timeout=CLOSE_GRACE)
            if not task.done():
                task.cancel()
                await asyncio.wait({task})
    finally:
        reader.cancel()
        if not task.done():
            task.cancel()
    failed = not task.cancelled() and task.exception() is not None
    if failed and not isinstance(task.exception(), ClientDisconnected):
        log.error("mounted ASGI application raised on a websocket", exc_info=task.exception())
    if not ws.closed:
        # The app returned, or failed, without closing.
        await ws.close(1011 if failed else 1000)
