---
description: Serve a Django, Starlette or FastAPI application under a prefix with app.mount, and move a service to Oxbrook a route at a time.
---

# Mounting ASGI apps

```python
from legacy.asgi import application    # Django, Starlette, FastAPI, any ASGI 3 app

app = App()
app.mount("/legacy", application)
```

Every request for `/legacy` or a path under it, in any method, goes to the
mounted application. The rest of the app is unchanged. This is how an existing
service moves to Oxbrook: the old application keeps answering what has not
moved yet, and each route that moves becomes an Oxbrook route.

Oxbrook is its own server rather than an ASGI framework: requests are parsed
and routed in Rust and handlers are given a request object, not an ASGI scope.
A mount is the boundary where the two meet. The mounted application is given
the request the way an ASGI server would give it, and nothing else in the app
needs to know it is there.

## Moving a route at a time

Mounted at `"/"`, the old application answers whatever no Oxbrook route
matches:

```python
app = App()

@app.get("/api/orders/{order_id}")       # moved
async def order(request: Request, order_id: int):
    ...

app.mount("/", legacy_application)       # everything else
```

A route is more specific than the mount, so `GET /api/orders/7` reaches the
Oxbrook handler. A request the route does not take, such as `DELETE
/api/orders/7`, still goes to the old application until a handler for it
exists here too.

## What the application sees

The scope is the one a reverse proxy in front of uvicorn would produce for an
application served under a path prefix:

| key | value |
|---|---|
| `path` | the whole path, decoded: `/legacy/users/7` |
| `root_path` | the prefix: `/legacy`, or `""` at `"/"` |
| `raw_path`, `query_string` | as the client sent them |
| `headers` | every header, one pair per occurrence, names lowercased |
| `http_version` | `"1.0"`, `"1.1"` or `"2"` |
| `scheme` | `https` when the server has a certificate |
| `client` | the client's address, through `trusted_proxies`, with port `0` |
| `state` | a copy of what the application's lifespan set, on this worker loop |
| `user` | the `Principal` the mount's `auth=` found; absent when nobody was |

Frameworks find their own routes by removing `root_path` from `path`, and build
URLs with it in front. Django's `reverse()` and Starlette's `url_for` both
return `/legacy/...` without any configuration, and FastAPI serves its own
OpenAPI document and docs page under the prefix.

The request body arrives as it is sent, in `http.request` messages, bounded by
`max_body` and `request_timeout` like any streamed body. A body over the limit
is answered `413` by the server; the application sees the client leave.

## What it sends

A response whose body comes in one message, as most do, is sent with its
length. One sent in several messages is streamed: `send` waits while the
connection has no room, so a slow client slows the application rather than
filling memory. The headers are passed on as given, repeated ones included,
except those that describe the connection (`Connection`, `Keep-Alive`,
`Transfer-Encoding`), which are the server's.

An application that fails before it starts its response is answered `500`,
with the exception in the log and nothing about it in the response. One that
fails after, or returns without finishing its body, has the connection closed
without ending the response, so the client reports an error rather than a
shorter body.

When the client leaves, the next `receive` says `http.disconnect` and the next
`send` raises `OSError`. The application has a second to finish on that before
it is cancelled. One that has not answered yet when its client leaves, or when
`request_timeout` passes, is cancelled at once, as a handler is.

Work after the response, such as a Starlette background task, runs once the
response is out and counts against `max_concurrency` until it ends, like
[`after_response`](after-response.md) work.

## A route like any other

The mount's requests are routes of the Oxbrook app, so everything that applies
to a route applies to them:

```python
app.mount("/admin", admin_application, auth=staff, rate_limit=RateLimit("10/second"))
```

- `auth=` and `rate_limit=` on the mount, and the app's own defaults. The
  caller `auth=` found reaches the application as `scope["user"]`, which is
  Starlette's `request.user`: its `subject`, `scopes` and `roles` are there to
  check, and the application need not authenticate the request again.
- The app's middleware and exception handlers.
- CORS, compression, metrics, telemetry and the access log.

Configure CORS in one of the two applications, not both, or a response
carries its headers twice. The mount's routes are left out of the OpenAPI
document, since they are the other application's to describe, and are never
offered to agents.

A router can mount an application too, under its own prefix and its own
declarations:

```python
admin = Router(prefix="/admin", auth=staff)

@admin.middleware
async def audit(request, call_next):
    ...

admin.mount("/legacy", legacy_admin)     # /admin/legacy, staff only, audited
admin.mount("/", admin_dashboard)        # /admin itself
app.include(admin)
```

The router's middleware, exception handlers, `auth=` and `rate_limit=` apply
to the mount, and those of the routers that include it, unless the mount
declares its own. `"/"` mounts the application at the router's own prefix.

`oxbrook routes` lists a mount as one row, naming the application's type:

```
METHOD  PATH        HANDLER                                 NOTES
*       /legacy/*   django.core.handlers.asgi.ASGIHandler   asgi app; public
```

## WebSockets

A WebSocket request under the prefix is passed to the application as a
`websocket` scope, and the application decides before the handshake, as ASGI
expects:

- `websocket.accept` opens the socket, with the subprotocol and headers the
  application chose, such as a cookie;
- `websocket.close` refuses it with `403`;
- a `websocket.http.response.start` and its body refuse it with that
  response, a `401` with a message for instance;
- an application that fails before deciding is answered `500`, and one that
  returns without deciding `403`.

Starlette's `WebSocketRoute`, FastAPI's `@app.websocket` and anything else
written for ASGI work unchanged. `auth=` on the mount is checked before the
application sees the request, and its `Principal` is `scope["user"]` here too.

Once open, frames pass in both directions as they arrive. A `send` waits while
the connection has no room, so a slow client slows the application. When the
client closes, the next `receive` is `websocket.disconnect`, and the
application has a second to return. One that returns without closing has the
socket closed normally, and one that fails has it closed with `1011`.

The peer's close code is not passed on: `websocket.disconnect` carries `1005`,
the code for none.

## Lifespans

The application's lifespan runs on every worker loop, once per loop, the way
[`worker_lifespan`](lifespan.md) does. A database pool or an HTTP client made
in its startup is that loop's own, and the requests that loop serves see it in
their `state`. That is what keeps a pool working: an asyncio pool made on one
loop cannot be used from another.

Startup work that must happen once per process, such as a migration, belongs
in the Oxbrook app's own `lifespan`, not the mounted application's.

An application that does not support the lifespan protocol, such as Django's,
is served without one. A startup that reports failure stops the server, naming
the mount.

## Not supported

- **ASGI middleware around Oxbrook routes.** ASGI middleware expects to own the
  response, and an Oxbrook response is built and sent in Rust. The protections
  such middleware usually adds — CORS, compression, rate limits, metrics,
  tracing, sessions, authentication — are built in.
- **ASGI 2 applications.** Wrap one with
  `asgiref.compatibility.guarantee_single_callable` first.
