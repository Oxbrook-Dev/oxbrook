#!/usr/bin/env python3
"""ASGI applications mounted with `app.mount`.

The protocol is checked with small hand-written ASGI apps, each looking at one
promise from the app's side: the scope it is given, the body it receives, what
happens to what it sends, the lifespan on every worker loop. Then real
frameworks, the reason the feature exists: Starlette, FastAPI and Django
apps served under a prefix, with their own routing, URL building, streaming
and background work. Each framework that is not installed prints SKIP.

Around both, the promise that a mounted app's requests are routes of the
Oxbrook app: `auth=`, rate limits and middleware apply to them, a body over
`max_body` is a 413 before the app could buffer it, and they stay out of the
OpenAPI document.
"""
import asyncio
import contextlib
import importlib.util
import json
import logging
import sys
import threading
import time

import httpx
from oxbrook import App, RateLimit, Request, Router
from oxbrook.auth import Bearer, Principal
from oxbrook.testing import TestClient

failures: list[str] = []


def check(cond: bool, msg: str) -> None:
    if not cond:
        failures.append(msg)


def wait_until(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


class Captured(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def read_cut(client: TestClient, path: str) -> tuple[bytes, Exception | None]:
    """The body a streamed reply delivered, and the error that ended it."""
    got = bytearray()
    try:
        with client.stream("GET", path) as response:
            for piece in response.iter_bytes():
                got.extend(piece)
    except Exception as exc:
        return bytes(got), exc
    return bytes(got), None


async def reply(send, status=200, body=b"", headers=()):
    await send({"type": "http.response.start", "status": status, "headers": list(headers)})
    await send({"type": "http.response.body", "body": body})


async def read_body(receive) -> tuple[bytes, int]:
    """The whole request body, and how many messages it came in."""
    body, count = bytearray(), 0
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            raise ConnectionError("disconnected while reading")
        count += 1
        body.extend(message.get("body", b""))
        if not message.get("more_body"):
            return bytes(body), count


# ---- the scope ---------------------------------------------------------------


async def scope_echo(scope, receive, send):
    if scope["type"] != "http":
        raise ValueError("http only")  # the way Django refuses a lifespan
    shown = {
        key: scope[key] for key in
        ("type", "http_version", "method", "scheme", "path", "root_path", "client", "server")
    }
    shown["asgi"] = scope["asgi"]
    shown["raw_path"] = scope["raw_path"].decode("latin-1")
    shown["query_string"] = scope["query_string"].decode("latin-1")
    shown["headers"] = [[n.decode("latin-1"), v.decode("latin-1")] for n, v in scope["headers"]]
    shown["state"] = "state" in scope
    shown["user"] = getattr(scope.get("user"), "subject", None)
    shown["has_user"] = "user" in scope
    await reply(send, body=json.dumps(shown).encode(),
                headers=[(b"content-type", b"application/json")])


def the_scope() -> None:
    app = App(openapi_url=None, docs_url=None)
    app.mount("/m", scope_echo)
    with TestClient(app) as client:
        r = client.get("/m/a%20b/%C3%A9?x=1&y=%20",
                       headers=[("x-dup", "one"), ("x-dup", "two"), ("x-latin", b"caf\xe9")])
        check(r.status_code == 200, f"scope echo answered {r.status_code}")
        s = r.json()
        check(s["type"] == "http" and s["method"] == "GET" and s["scheme"] == "http",
              f"type/method/scheme: {s}")
        check(s["asgi"] == {"version": "3.0", "spec_version": "2.4"}, f"asgi: {s['asgi']}")
        check(s["http_version"] == "1.1", f"http_version over HTTP/1.1: {s['http_version']}")
        check(s["path"] == "/m/a b/é", f"path is decoded and whole: {s['path']!r}")
        check(s["raw_path"] == "/m/a%20b/%C3%A9", f"raw_path is as sent: {s['raw_path']!r}")
        check(s["root_path"] == "/m", f"root_path is the prefix: {s['root_path']!r}")
        check(s["query_string"] == "x=1&y=%20", f"query_string is raw: {s['query_string']!r}")
        check(s["client"] == ["127.0.0.1", 0], f"client: {s['client']}")
        check(s["server"] is None, f"server: {s['server']}")
        check(s["state"] is False, "an app without a lifespan got a state")
        dup = [v for n, v in s["headers"] if n == "x-dup"]
        check(dup == ["one", "two"], f"a repeated header is one pair per occurrence: {dup}")
        latin = [v for n, v in s["headers"] if n == "x-latin"]
        check(latin == ["caf\xe9"], f"a header that is not ASCII arrives as its bytes: {latin}")
        check(all(n == n.lower() for n, _ in s["headers"]), "header names are lowercased")

        # The prefix alone, and with a slash, are the app's too.
        for path in ("/m", "/m/"):
            r = client.get(path)
            check(r.status_code == 200 and r.json()["path"] == path,
                  f"{path} did not reach the app whole: {r.status_code} {r.text[:80]}")
        for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"):
            r = client.request(method, "/m/x")
            seen = None if method == "HEAD" else r.json()["method"]
            check(r.status_code == 200 and (method == "HEAD" or seen == method),
                  f"{method} reached the app as {seen} ({r.status_code})")

        # Over HTTP/2 the scope says so.
        with httpx.Client(http1=False, http2=True, base_url=client.base_url) as h2:
            r = h2.get("/m/x")
            check(r.http_version == "HTTP/2" and r.json()["http_version"] == "2",
                  f"http_version over HTTP/2: {r.http_version} {r.text[:80]}")

    # Mounted at the root, the app's root_path is empty and every path is its.
    root = App(openapi_url=None, docs_url=None)
    root.mount("/", scope_echo)
    with TestClient(root) as client:
        s = client.get("/anything/here").json()
        check(s["root_path"] == "" and s["path"] == "/anything/here",
              f"a root mount: root_path {s['root_path']!r}, path {s['path']!r}")
        check(client.get("/").json()["path"] == "/", "a root mount did not answer /")


# ---- the request body ----------------------------------------------------------


def the_request_body() -> None:
    seen: dict = {}

    async def counting(scope, receive, send):
        if scope["type"] != "http":
            raise ValueError("http only")
        body, count = await read_body(receive)
        seen["count"] = count
        seen["after"] = None
        # Once the body is read, the next message is the end of the request,
        # sent when the response is over.
        waiting = asyncio.ensure_future(receive())
        await asyncio.sleep(0.05)
        seen["early"] = waiting.done()
        await reply(send, body=str(len(body)).encode())
        seen["after"] = (await waiting)["type"]

    big = bytes(range(256)) * 8192  # 2 MiB
    app = App(openapi_url=None, docs_url=None)
    app.mount("/m", counting)

    def chunks(data, size):
        for i in range(0, len(data), size):
            yield data[i:i + size]

    with TestClient(app, max_body=1 << 20) as client:
        r = client.post("/m/up", content=big[: 1 << 19])
        check(r.status_code == 200 and r.text == str(1 << 19),
              f"a 512 KiB body: {r.status_code} {r.text[:60]}")
        check(seen.get("early") is False, "receive answered before the response was over")
        check(wait_until(lambda: seen.get("after") == "http.disconnect"),
              f"receive after the body was not the disconnect: {seen.get('after')}")

        r = client.get("/m/empty")
        check(r.text == "0" and seen["count"] == 1,
              f"an empty body is one message: {r.text} in {seen.get('count')}")

        # Over the limit: refused 413 by the server, never a 500 from an app
        # that saw its body cut off.
        seen.clear()
        with httpx.Client(base_url=client.base_url, timeout=10) as raw:
            r = raw.post("/m/up", content=chunks(big, 65536))
        check(r.status_code == 413, f"a body over max_body answered {r.status_code}")
        check(r.headers.get("content-type", "").startswith("application/problem+json"),
              f"the 413 is problem details: {r.headers.get('content-type')}")


# ---- the response ------------------------------------------------------------


def the_response() -> None:
    finished = threading.Event()

    async def responses(scope, receive, send):
        path = scope["path"]
        if path == "/m/stream":
            await send({"type": "http.response.start", "status": 201,
                        "headers": [(b"content-type", b"text/plain"), (b"x-kind", b"stream")]})
            for i in range(3):
                await send({"type": "http.response.body", "body": f"{i};".encode(),
                            "more_body": True})
            await send({"type": "http.response.body", "body": b"", "more_body": False})
        elif path == "/m/sized":
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-length", b"6")]})
            await send({"type": "http.response.body", "body": b"abc", "more_body": True})
            await send({"type": "http.response.body", "body": b"def"})
        elif path == "/m/nothing":
            await send({"type": "http.response.start", "status": 204, "headers": []})
            await send({"type": "http.response.body"})
        elif path == "/m/redirect":
            await reply(send, 302, headers=[(b"location", b"/m/there")])
        elif path == "/m/headers":
            await reply(send, body=b"ok", headers=[
                (b"content-type", b"text/plain"),
                (b"set-cookie", b"a=1; Path=/"), (b"set-cookie", b"b=2; Path=/"),
                (b"connection", b"close"), (b"keep-alive", b"timeout=5"),
                (b"content-length", b"999"),
                (b"x-utf8", "caf\xe9".encode()),
            ])
        elif path == "/m/head":
            # How a framework answers HEAD: the GET's headers, no body.
            await reply(send, headers=[(b"content-type", b"text/plain"),
                                        (b"content-length", b"42")])
        elif path == "/m/background":
            await reply(send, body=b"answered")
            await asyncio.sleep(0.2)  # work after the response, like a background task
            finished.set()

    app = App(openapi_url=None, docs_url=None)
    app.mount("/m", responses)
    with TestClient(app) as client:
        r = client.get("/m/stream")
        check(r.status_code == 201 and r.text == "0;1;2;" and r.headers.get("x-kind") == "stream",
              f"a streamed body: {r.status_code} {r.text!r} {dict(r.headers)}")
        check(r.headers.get("transfer-encoding") == "chunked",
              f"a stream without a length is chunked: {dict(r.headers)}")

        r = client.get("/m/sized")
        check(r.text == "abcdef" and r.headers.get("content-length") == "6"
              and "transfer-encoding" not in r.headers,
              f"a stream with its length sent as one: {dict(r.headers)} {r.text!r}")

        r = client.get("/m/nothing")
        check(r.status_code == 204 and "content-type" not in r.headers,
              f"a 204 the app gave no type gained one: {dict(r.headers)}")
        r = client.get("/m/redirect", follow_redirects=False)
        check(r.status_code == 302 and r.headers.get("location") == "/m/there"
              and "content-type" not in r.headers,
              f"a redirect: {r.status_code} {dict(r.headers)}")

        r = client.get("/m/headers")
        check(r.headers.get_list("set-cookie") == ["a=1; Path=/", "b=2; Path=/"],
              f"repeated set-cookie: {r.headers.get_list('set-cookie')}")
        check(r.headers.get("content-length") == "2",
              f"the server writes a whole body's length: {r.headers.get('content-length')}")
        check("keep-alive" not in r.headers, "a connection header reached the client")
        check(r.headers.get("x-utf8") is not None, "a UTF-8 header value was lost")
        # The connection stays usable: `connection: close` was the app's
        # opinion of a connection it does not own.
        check(client.get("/m/headers").status_code == 200, "the connection did not survive")

        r = client.head("/m/head")
        check(r.status_code == 200 and r.headers.get("content-length") == "42" and not r.content,
              f"HEAD keeps the length the app gave: {dict(r.headers)}")

        started = time.monotonic()
        r = client.get("/m/background")
        took = time.monotonic() - started
        check(r.text == "answered" and took < 0.15,
              f"the response waited for work after it: {took:.2f}s")
        check(finished.wait(5), "work the app did after its response never finished")


def failures_in_the_app() -> None:
    cancelled = threading.Event()
    left = threading.Event()

    async def failing(scope, receive, send):
        path = scope["path"]
        if path == "/m/before":
            raise LookupError("secret detail")
        if path == "/m/silent":
            return
        if path == "/m/half":
            await send({"type": "http.response.start", "status": 200, "headers": []})
            return
        if path == "/m/during":
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"partial", "more_body": True})
            raise RuntimeError("mid-stream")
        if path == "/m/forever":
            await send({"type": "http.response.start", "status": 200, "headers": []})
            try:
                while True:
                    await send({"type": "http.response.body", "body": b"x" * 1024,
                                "more_body": True})
            except OSError:
                left.set()
                raise
        if path == "/m/hang":
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                cancelled.set()
                raise
        if path == "/m/twice":
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.start", "status": 200, "headers": []})

    captured = Captured()
    logging.getLogger("oxbrook").addHandler(captured)
    app = App(openapi_url=None, docs_url=None)
    app.mount("/m", failing)
    try:
        with TestClient(app, timeout=3) as client:
            r = client.get("/m/before")
            check(r.status_code == 500 and "secret" not in r.text,
                  f"an app raising before its response: {r.status_code} {r.text[:120]}")
            check(any(r.exc_info and isinstance(r.exc_info[1], LookupError)
                      for r in captured.records),
                  "the app's exception did not reach the log")

            r = client.get("/m/silent")
            check(r.status_code == 500, f"an app that sent nothing answered {r.status_code}")

            for path in ("/m/half", "/m/during", "/m/twice"):
                got, error = read_cut(client, path)
                check(error is not None and b"partial".startswith(got),
                      f"{path}: a response the app did not finish looked complete: "
                      f"{got!r} {error!r}")

            # The client leaving mid-stream: the app's next send raises.
            with client.stream("GET", "/m/forever") as response:
                for _ in response.iter_bytes():
                    break
            check(left.wait(5), "the app's send did not raise once its client had gone")

            # Before the response: the app is cancelled, like a handler.
            with httpx.Client(base_url=client.base_url, timeout=0.3) as quick:
                try:
                    quick.get("/m/hang")
                except httpx.TimeoutException:
                    pass
            check(cancelled.wait(5), "an app whose client left before it answered ran on")
    finally:
        logging.getLogger("oxbrook").removeHandler(captured)


# ---- the lifespan ------------------------------------------------------------


def the_lifespan() -> None:
    events: list[tuple] = []
    lock = threading.Lock()

    def note(*event) -> None:
        with lock:
            events.append(event)

    async def with_lifespan(scope, receive, send):
        if scope["type"] == "lifespan":
            loop = id(asyncio.get_running_loop())
            message = await receive()
            assert message["type"] == "lifespan.startup"
            scope["state"]["loop"] = loop
            note("startup", loop)
            await send({"type": "lifespan.startup.complete"})
            message = await receive()
            assert message["type"] == "lifespan.shutdown"
            note("shutdown", loop)
            await send({"type": "lifespan.shutdown.complete"})
            return
        scope["state"]["mine"] = True  # a request's own copy
        same = scope["state"].get("loop") == id(asyncio.get_running_loop())
        await reply(send, body=json.dumps({"same": same, "keys": sorted(scope["state"])}).encode())

    app = App(openapi_url=None, docs_url=None)
    app.mount("/m", with_lifespan)
    with TestClient(app, workers=2) as client:
        answers = [client.get(f"/m/{i}").json() for i in range(20)]
        starts = {e[1] for e in events if e[0] == "startup"}
        check(len(starts) == 2, f"two worker loops ran {len(starts)} startups: {events}")
        check(all(a["same"] for a in answers),
              "a request saw state from another loop's startup")
        check(all(a["keys"] == ["loop", "mine"] for a in answers),
              f"a request's state is not its own copy: {answers[:3]}")
    stops = {e[1] for e in events if e[0] == "shutdown"}
    check(stops == starts, f"shutdown did not run on every loop that started: {events}")

    # An app that refuses the protocol is served without it.
    plain = App(openapi_url=None, docs_url=None)
    plain.mount("/m", scope_echo)
    with TestClient(plain) as client:
        check(client.get("/m/x").status_code == 200, "an app without a lifespan was not served")

    async def failing(scope, receive, send):
        if scope["type"] == "lifespan":
            await receive()
            await send({"type": "lifespan.startup.failed", "message": "no database"})
            return
        await reply(send)

    broken = App(openapi_url=None, docs_url=None)
    broken.mount("/m", failing)
    try:
        with TestClient(broken):
            failures.append("a server whose mounted app failed to start started anyway")
    except RuntimeError as exc:
        check("/m" in str(exc) and "no database" in str(exc),
              f"the startup failure does not say which app or why: {exc}")


# ---- a route like any other --------------------------------------------------


def routes_like_any_other() -> None:
    seen: list[str] = []

    async def check_token(token: str):
        return Principal(subject="staff") if token == "good" else None

    staff = Bearer(verify=check_token)
    app = App(openapi_url="/openapi.json", docs_url=None)

    @app.middleware
    async def around(request: Request, call_next):
        seen.append(request.path)
        reply = await call_next(request)
        reply.headers["x-wrapped"] = "yes"
        return reply

    app.mount("/admin", scope_echo, auth=staff)
    app.mount("/limited", scope_echo, rate_limit=RateLimit("2/minute"))

    @app.get("/admin-status")
    async def status(_: Request):
        return {"ok": True}

    with TestClient(app) as client:
        r = client.get("/admin/users")
        check(r.status_code == 401, f"auth= on a mount let a stranger in: {r.status_code}")
        r = client.get("/admin/users", headers={"authorization": "Bearer good"})
        check(r.status_code == 200 and r.json()["path"] == "/admin/users",
              f"auth= refused a valid token: {r.status_code}")
        check(r.json()["user"] == "staff",
              f"the app was not told who auth= found: {r.json().get('user')}")

        check(r.headers.get("x-wrapped") == "yes" and "/admin/users" in seen,
              "app middleware did not run around a mounted app")
        answers = [client.get("/limited/x") for _ in range(3)]
        codes = [r.status_code for r in answers]
        check(answers[0].json()["has_user"] is False, "an app behind no auth= was given a user")
        check(codes == [200, 200, 429], f"rate_limit= on a mount: {codes}")
        paths = client.get("/openapi.json").json()["paths"]
        check(list(paths) == ["/admin-status"], f"mounted routes reached OpenAPI: {list(paths)}")

    # Mounted at the root, the app's own routes come first.
    root = App(openapi_url=None, docs_url=None)

    @root.get("/new")
    async def new(_: Request):
        return {"new": True}

    root.mount("/", scope_echo)
    with TestClient(root) as client:
        check(client.get("/new").json() == {"new": True}, "a root mount shadowed a route")
        r = client.post("/new")
        check(r.status_code == 200 and r.json()["method"] == "POST",
              f"a method the route lacks did not fall through to the mount: {r.status_code}")
        check(client.get("/old").json()["path"] == "/old", "the rest did not reach the mount")


def websockets_reach_the_app() -> None:
    """The app decides before the handshake: accept, with its subprotocol and
    headers; close, which refuses; or an HTTP response of its own."""
    import websockets
    from websockets.exceptions import ConnectionClosed, InvalidStatus

    told: dict = {}
    gone = threading.Event()

    async def sockets(scope, receive, send):
        if scope["type"] == "http":
            await reply(send, body=b"plain http")
            return
        if scope["type"] != "websocket":
            raise ValueError("no lifespan")
        assert (await receive())["type"] == "websocket.connect"
        path = scope["path"][len(scope["root_path"]):]
        if path == "/echo":
            told.update(scheme=scope["scheme"], root=scope["root_path"],
                        offered=scope["subprotocols"], user=getattr(scope.get("user"),
                                                                    "subject", None),
                        extensions=scope["extensions"])
            chosen = "v2" if "v2" in scope["subprotocols"] else None
            await send({"type": "websocket.accept", "subprotocol": chosen,
                        "headers": [(b"set-cookie", b"seen=1")]})
            while True:
                message = await receive()
                if message["type"] == "websocket.disconnect":
                    gone.set()
                    return
                if message.get("text") == "bye":
                    await send({"type": "websocket.close", "code": 4001, "reason": "asked"})
                    return
                if message.get("text") is not None:
                    await send({"type": "websocket.send", "text": message["text"].upper()})
                else:
                    await send({"type": "websocket.send", "bytes": message["bytes"][::-1]})
        elif path == "/refuse":
            await send({"type": "websocket.close", "code": 1008})
        elif path == "/deny":
            await send({"type": "websocket.http.response.start", "status": 401,
                        "headers": [(b"content-type", b"text/plain")]})
            await send({"type": "websocket.http.response.body", "body": b"log in first"})
        elif path == "/crash":
            raise RuntimeError("before accepting")
        elif path == "/silent":
            return
        elif path == "/brief":
            await send({"type": "websocket.accept"})
            await send({"type": "websocket.send", "text": "hello"})

    async def check_token(token: str):
        return Principal(subject="ana") if token == "good" else None

    app = App(openapi_url=None, docs_url=None)
    app.mount("/ws", sockets)
    app.mount("/private", sockets, auth=Bearer(verify=check_token))

    async def scenario(base: str) -> None:
        async with websockets.connect(base + "/ws/echo", subprotocols=["v1", "v2"]) as ws:
            check(ws.subprotocol == "v2", f"the app's subprotocol: {ws.subprotocol}")
            check(ws.response.headers.get("set-cookie") == "seen=1",
                  f"the accept's headers: {dict(ws.response.headers)}")
            await ws.send("hi")
            check(await ws.recv() == "HI", "a text frame round trip")
            await ws.send(b"abc")
            check(await ws.recv() == b"cba", "a binary frame round trip")
            await ws.send("bye")
            try:
                await ws.recv()
                failures.append("the app's close did not close the socket")
            except ConnectionClosed as exc:
                check(exc.rcvd is not None and exc.rcvd.code == 4001,
                      f"the app's close code: {exc.rcvd}")
        check(told.get("scheme") == "ws" and told.get("root") == "/ws"
              and told.get("offered") == ["v1", "v2"] and told.get("user") is None
              and "websocket.http.response" in told.get("extensions", {}),
              f"the socket scope: {told}")

        async with websockets.connect(base + "/ws/echo"):
            pass
        check(gone.wait(5), "the app was not told the client closed")

        for path, status in (("/ws/refuse", 403), ("/ws/deny", 401), ("/ws/crash", 500),
                             ("/ws/silent", 403), ("/private/echo", 401)):
            try:
                async with websockets.connect(base + path):
                    failures.append(f"{path} opened a socket the app did not accept")
            except InvalidStatus as exc:
                check(exc.response.status_code == status,
                      f"{path}: refused {exc.response.status_code}, not {status}")
                if path == "/ws/deny":
                    check(exc.response.body == b"log in first",
                          f"the app's own refusal body: {exc.response.body!r}")

        async with websockets.connect(base + "/ws/brief") as ws:
            check(await ws.recv() == "hello", "a message before the app returned")
            try:
                await ws.recv()
            except ConnectionClosed as exc:
                check(exc.rcvd is not None and exc.rcvd.code == 1000,
                      f"an app that returned without closing: {exc.rcvd}")

        told.clear()
        async with websockets.connect(base + "/private/echo",
                                      additional_headers={"authorization": "Bearer good"}) as ws:
            await ws.send("x")
            check(await ws.recv() == "X", "a socket behind auth= did not work")
        check(told.get("user") == "ana", f"the socket scope lacks who auth= found: {told}")

        # Many at once, on several loops: each socket's app call must carry
        # on from its gate to its handler.
        async def one(i: int) -> str:
            async with websockets.connect(base + "/ws/echo") as ws:
                await ws.send(f"n{i}")
                return await ws.recv()
        got = await asyncio.gather(*(one(i) for i in range(24)))
        check(got == [f"N{i}" for i in range(24)], f"concurrent sockets: {got}")

    with TestClient(app, workers=3) as client:
        asyncio.run(scenario(client.ws_url))
        r = client.get("/ws/echo")
        check(r.status_code == 200 and r.text == "plain http",
              f"a plain GET beside a socket: {r.status_code} {r.text!r}")


def routers_mount_apps() -> None:
    """A mount on a router is under its prefix and its declarations, and those
    of the routers that include it."""
    seen: list[str] = []
    started = threading.Event()

    async def check_token(token: str):
        return Principal(subject="staff") if token == "good" else None

    async def with_lifespan(scope, receive, send):
        if scope["type"] == "lifespan":
            await receive()
            started.set()
            await send({"type": "lifespan.startup.complete"})
            await receive()
            await send({"type": "lifespan.shutdown.complete"})
            return
        await scope_echo(scope, receive, send)

    inner = Router(prefix="/admin", auth=Bearer(verify=check_token))

    @inner.middleware
    async def mark(request: Request, call_next):
        seen.append(request.path)
        reply = await call_next(request)
        reply.headers["x-router"] = "inner"
        return reply

    inner.mount("/legacy", with_lifespan)
    inner.mount("/", scope_echo, auth=None)    # the router's own prefix, public
    outer = Router(prefix="/v1")
    outer.include(inner)
    app = App(openapi_url=None, docs_url=None)
    app.include(outer)
    check(len(app.asgi_mounts) == 2, f"the app knows {len(app.asgi_mounts)} mounts, not 2")

    with TestClient(app) as client:
        check(started.wait(5), "a router mount's lifespan did not run")
        r = client.get("/v1/admin/legacy/x")
        check(r.status_code == 401, f"the router's auth= did not cover its mount: {r.status_code}")
        r = client.get("/v1/admin/legacy/x", headers={"authorization": "Bearer good"})
        check(r.status_code == 200 and r.json()["root_path"] == "/v1/admin/legacy"
              and r.json()["path"] == "/v1/admin/legacy/x",
              f"a router mount's paths: {r.status_code} {r.text[:120]}")
        check(r.headers.get("x-router") == "inner" and "/v1/admin/legacy/x" in seen,
              "the router's middleware did not run around its mount")
        r = client.get("/v1/admin/anything")
        check(r.status_code == 200 and r.json()["root_path"] == "/v1/admin",
              f"a mount at the router's own prefix: {r.status_code} {r.text[:120]}")

    late = Router(prefix="/late")
    App(openapi_url=None, docs_url=None).include(late)
    try:
        late.mount("/x", scope_echo)
        failures.append("a router accepted a mount after it was included")
    except RuntimeError:
        pass
    try:
        Router(prefix="/r").mount("/x", object())
        failures.append("Router.mount accepted something that is not an ASGI app")
    except TypeError:
        pass
    twice = Router(prefix="/r")
    twice.mount("/x", scope_echo)
    try:
        twice.mount("/x", scope_echo)
        failures.append("a router accepted two mounts at one prefix")
    except ValueError:
        pass


def refusals() -> None:
    app = App(openapi_url=None, docs_url=None)

    @app.get("/m/{name}")
    async def taken(_: Request, name: str):
        return name

    try:
        app.mount("/m", scope_echo)
        failures.append("a mount over a route's path was accepted")
    except ValueError:
        pass
    check(not app.asgi_mounts and all(r.asgi is None for r in app.routes),
          "a refused mount left routes behind")

    app.mount("/other", scope_echo)
    for bad, why in (("/other", "the same prefix twice"), ("other", "no leading slash"),
                     ("/x/", "a trailing slash"), ("", "no prefix")):
        try:
            app.mount(bad, scope_echo)
            failures.append(f"mount accepted {why}: {bad!r}")
        except ValueError:
            pass

    def sync_app(scope, receive, send):
        return None

    class Asgi2:
        def __init__(self, scope):
            self.scope = scope

        async def __call__(self, receive, send):
            return None

    for bad in (sync_app, Asgi2, object()):
        try:
            app.mount("/bad", bad)
            failures.append(f"mount accepted {bad!r}, which is not an ASGI 3 app")
        except TypeError as exc:
            check("ASGI 3" in str(exc), f"the refusal does not name what is wanted: {exc}")

    static = App(openapi_url=None, docs_url=None)
    static.static("/files", ".")
    try:
        static.mount("/files", scope_echo)
        failures.append("a mount over static files was accepted")
    except ValueError:
        pass


# ---- real frameworks -----------------------------------------------------------


def starlette_app() -> None:
    if importlib.util.find_spec("starlette") is None:
        print("  starlette_app: SKIP (starlette not installed)")
        return
    from starlette.applications import Starlette
    from starlette.background import BackgroundTask
    from starlette.responses import JSONResponse, PlainTextResponse, StreamingResponse
    from starlette.routing import Route, WebSocketRoute

    done = threading.Event()

    async def shout(ws):
        await ws.accept()
        async for text in ws.iter_text():
            await ws.send_text(text.upper())

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        yield {"pool": id(asyncio.get_running_loop())}

    async def hello(request):
        return JSONResponse({
            "path": request.url.path,
            "url": str(request.url_for("hello")),
            "same_loop": request.state.pool == id(asyncio.get_running_loop()),
            "q": request.query_params.get("q"),
        })

    async def echo(request):
        body = await request.body()
        return PlainTextResponse(body[::-1], background=BackgroundTask(done.set))

    async def stream(_request):
        async def lines():
            for i in range(3):
                yield f"{i}\n"
        return StreamingResponse(lines(), media_type="text/plain")

    async def whoami(request):
        return JSONResponse({"subject": request.user.subject,
                             "scopes": sorted(request.user.scopes)})

    async def check_token(token: str):
        return Principal(subject="ana", scopes={"read"}) if token == "good" else None

    secure = Starlette(routes=[Route("/whoami", whoami)])

    legacy = Starlette(routes=[
        Route("/hello", hello, name="hello"),
        Route("/echo", echo, methods=["POST"]),
        Route("/stream", stream),
        WebSocketRoute("/shout", shout),
    ], lifespan=lifespan)
    app = App(openapi_url=None, docs_url=None)
    app.mount("/legacy", legacy)
    app.mount("/secure", secure, auth=Bearer(verify=check_token))
    with TestClient(app, workers=2) as client:
        r = client.get("/secure/whoami", headers={"authorization": "Bearer good"})
        check(r.status_code == 200 and r.json() == {"subject": "ana", "scopes": ["read"]},
              f"starlette's request.user is not who auth= found: {r.status_code} {r.text}")
        r = client.get("/legacy/hello?q=1")
        body = r.json()
        check(body["path"] == "/legacy/hello" and body["q"] == "1",
              f"starlette routing under a prefix: {body}")
        check(body["url"] == f"{client.base_url}/legacy/hello",
              f"starlette's url_for misses the prefix: {body['url']}")
        check(body["same_loop"], "starlette's lifespan state came from another loop")
        r = client.post("/legacy/echo", content=b"abc")
        check(r.text == "cba", f"starlette read the body: {r.text!r}")
        check(done.wait(5), "starlette's background task did not run")
        r = client.get("/legacy/stream")
        check(r.text == "0\n1\n2\n", f"starlette's StreamingResponse: {r.text!r}")
        check(client.get("/legacy/missing").status_code == 404, "starlette's own 404")

        import websockets

        async def talk() -> list:
            async with websockets.connect(client.ws_url + "/legacy/shout") as ws:
                answers = []
                for word in ("a", "b"):
                    await ws.send(word)
                    answers.append(await ws.recv())
                return answers
        check(asyncio.run(talk()) == ["A", "B"], "starlette's WebSocketRoute under the prefix")
        r = client.head("/legacy/hello")
        check(r.status_code == 200 and int(r.headers.get("content-length", 0)) > 0
              and not r.content, f"starlette HEAD: {dict(r.headers)}")


def fastapi_app() -> None:
    if importlib.util.find_spec("fastapi") is None:
        print("  fastapi_app: SKIP (fastapi not installed)")
        return
    from fastapi import FastAPI
    from pydantic import BaseModel

    class Item(BaseModel):
        name: str
        price: float

    legacy = FastAPI()

    @legacy.post("/items")
    async def create(item: Item) -> Item:
        return item

    app = App(openapi_url=None, docs_url=None)
    app.mount("/v1", legacy)
    with TestClient(app) as client:
        r = client.post("/v1/items", json={"name": "a", "price": 2})
        check(r.status_code == 200 and r.json() == {"name": "a", "price": 2.0},
              f"fastapi body validation: {r.status_code} {r.text[:80]}")
        r = client.post("/v1/items", json={"name": "a"})
        check(r.status_code == 422, f"fastapi's own 422: {r.status_code}")
        spec = client.get("/v1/openapi.json").json()
        check(spec.get("servers") == [{"url": "/v1"}] and "/items" in spec["paths"],
              f"fastapi's own document under the prefix: {spec.get('servers')}")
        check(client.get("/v1/docs").status_code == 200, "fastapi's docs page under the prefix")


def django_app() -> None:
    if importlib.util.find_spec("django") is None:
        print("  django_app: SKIP (django not installed)")
        return
    import django
    from django.conf import settings

    settings.configure(
        DEBUG=False, SECRET_KEY="x" * 50, ROOT_URLCONF=__name__, ALLOWED_HOSTS=["*"],
        MIDDLEWARE=[], INSTALLED_APPS=[], USE_TZ=True,
    )
    django.setup()
    from django.core.asgi import get_asgi_application
    from django.http import HttpResponseRedirect, JsonResponse, StreamingHttpResponse
    from django.urls import path, reverse
    from django.views.decorators.csrf import csrf_exempt

    def hello(request):
        return JsonResponse({
            "path": request.path, "path_info": request.path_info,
            "reverse": reverse("hello"), "cookies": request.COOKIES,
        })

    @csrf_exempt
    def form(request):
        return JsonResponse({"name": request.POST.get("name")})

    def moved(_request):
        response = HttpResponseRedirect(reverse("hello"))
        response.set_cookie("a", "1")
        response.set_cookie("b", "2")
        return response

    async def rows():
        for i in range(3):
            yield f"{i},"

    def export(_request):
        return StreamingHttpResponse(rows(), content_type="text/csv")

    global urlpatterns
    urlpatterns = [
        path("hello/", hello, name="hello"),
        path("form/", form),
        path("moved/", moved),
        path("export/", export),
    ]

    app = App(openapi_url=None, docs_url=None)
    app.mount("/dj", get_asgi_application())
    with TestClient(app, workers=2) as client:
        body = client.get("/dj/hello/", headers={"cookie": "x=1; y=2"}).json()
        check(body["path"] == "/dj/hello/" and body["path_info"] == "/hello/",
              f"django's path and path_info: {body}")
        check(body["reverse"] == "/dj/hello/", f"django's reverse misses the prefix: {body}")
        check(body["cookies"] == {"x": "1", "y": "2"}, f"django's cookies: {body['cookies']}")
        r = client.post("/dj/form/", data={"name": "été"})
        check(r.json() == {"name": "été"}, f"django's form parsing: {r.text}")
        r = client.get("/dj/moved/", follow_redirects=False)
        check(r.status_code == 302 and r.headers.get("location") == "/dj/hello/"
              and r.headers.get_list("set-cookie") == ["a=1; Path=/", "b=2; Path=/"],
              f"django's redirect: {r.status_code} {dict(r.headers)}")
        r = client.get("/dj/export/")
        check(r.text == "0,1,2," and r.headers.get("content-type") == "text/csv",
              f"django's streaming response: {r.text!r}")
        check(client.get("/dj/missing/").status_code == 404, "django's own 404")


def main() -> None:
    for step in (
        the_scope,
        the_request_body,
        the_response,
        failures_in_the_app,
        the_lifespan,
        routes_like_any_other,
        websockets_reach_the_app,
        routers_mount_apps,
        refusals,
        starlette_app,
        fastapi_app,
        django_app,
    ):
        before = len(failures)
        try:
            step()
            print(f"  {step.__name__}: {'ok' if len(failures) == before else 'FAIL'}")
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
