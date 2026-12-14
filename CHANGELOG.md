# Changelog

Every release, newest first, with what is merged but not yet released at the
top. While the version is `0.x`, a minor release may change the API and a patch
release does not; changes that break existing code are listed under
**Breaking** in the release that makes them.

## Unreleased

- **Fixed (security): a date or datetime parameter could take the server
  down.** A `date` or `datetime` path, query, header or cookie parameter
  accepted year 0, and a `datetime` accepted offsets of 24 hours or more,
  which Python cannot hold. Such a request answered `500` and kept its
  concurrency slot for good, so as many requests as the server had slots made
  it answer `503` to everything until restarted. Those values are now a `422`,
  and a request whose arguments cannot be built is answered `500` and gives
  its slot back, whatever the cause. Affects every earlier release.
- **Fixed: a `datetime` parameter keeps its fraction of a second.**
  `2026-09-06T14:30:00.5Z` arrived in the handler as `14:30:00`; it now
  arrives as `14:30:00.500000`, to the microsecond, as Python holds it.
- **Added: `app.dependency_overrides`.** `app.dependency_overrides[get_db] =
  fake_db` makes every `Depends(get_db)` on the app call `fake_db` instead,
  in handlers and in other dependencies, over HTTP and MCP alike, from the
  next request. It is how a test swaps a database or a client without
  rebuilding the app. See the testing guide.
- **Added: `app.mount(prefix, asgi_app)`, and `Router.mount`.** A Django,
  Starlette, FastAPI or any ASGI 3 application is served under a prefix, so a service can move to
  Oxbrook a route at a time with the old application answering the rest; at
  `"/"` it answers whatever no route matches. Its requests are routes of the
  app: `auth=`, `rate_limit=`, middleware, CORS, compression, metrics,
  `max_body` and `request_timeout` apply, and the `Principal` that `auth=`
  found is `scope["user"]`. The scope's `root_path` is the
  prefix, so the application builds its own URLs under it; bodies stream both
  ways with backpressure; its lifespan runs once per worker loop. WebSockets
  reach it too, and it accepts or refuses them before the handshake.
- **Changed: headers middleware adds to an accepted WebSocket upgrade are
  sent.** An authorizer's accepting reply used to lose them; they now go out
  with the `101`. The socket's handler runs on the same worker loop as its
  authorizer.
- **Fixed: a script that calls `app.run()` and goes on gets Ctrl-C back.**
  The server's handlers for `SIGINT` and `SIGTERM` used to stay for the life
  of the process, so after `run()` returned the script ignored Ctrl-C and a
  second `run()` ignored both. Python's handlers are now installed for the
  server's life and the previous ones restored after it. Windows is
  unchanged.
- **Fixed: a `HEAD` on a streamed route no longer says `Content-Length: 0`.**
  The length of a stream is not known, so it is left out, and a length the
  handler set itself is kept.
- **Added: `Security`.** `App(security=Security(allowed_hosts=[...]))`
  answers `400` to a request for any other host, before routing, and adds
  `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`,
  `Cross-Origin-Opener-Policy` and, over HTTPS, `Strict-Transport-Security`
  to every response, including the ones the server answers itself.
  `https_redirect=True` sends plain HTTP to HTTPS with a `308`, believing
  `X-Forwarded-Proto` only from `trusted_proxies`. A header a route sets
  itself is kept. Off unless set.
- **Middleware is about forty times faster with several worker loops.** Any
  middleware, the app's or a router's, used to rebuild its chain on every
  request, and part of that work pauses every thread on free-threaded Python.
  With four worker loops a route behind middleware served about 2,000 to
  4,000 requests a second; it now matches a route without any. The GIL build
  and single-loop servers were not affected.
- **Dependencies are faster.** A `Depends` route read each dependency's
  signature twice per request; it is now read once, when the route is
  registered. A route with two dependencies serves about 75% more requests
  a second with four worker loops, and about twice as many with one.
- **Fixed: pytest no longer warns about `TestClient`.** Importing it into a
  test module made pytest try to collect it as a test class.
- **The project lives at `github.com/Oxbrook-Dev/oxbrook`**, and the
  documentation at <https://oxbrook-dev.github.io/oxbrook/>. Old repository
  links redirect; the old documentation address does not. A template
  repository, `Oxbrook-Dev/oxbrook-template`, holds what `oxbrook new` writes.

## 0.5.0 — 2026-12-07

- **Breaking: a lifespan may not yield `keys`, `items`, `values` or `get`.**
  `request.state.keys` is the state's own mapping method, so a value yielded
  under one of those names was unreachable by attribute, and nothing said so
  until the method was used as the value. Startup now fails naming the key.
- **Breaking: other `Annotated` metadata on a path or query parameter is
  refused.** `multiple_of`, a length on a number, a constraint on a list
  itself or a default inside `Field(...)` raises `TypeError` at registration
  instead of registering and doing nothing.
- **Added: `Header()` and `Cookie()` parameters.** `idempotency_key: str |
  None = Header(None)` reads the `Idempotency-Key` header, and `theme: str =
  Cookie("light")` a cookie, coerced and checked in Rust like a query
  parameter: the same types, `Literal` and `Enum`, constraints, and a `422`
  located by the header's or cookie's name. Both appear in the OpenAPI
  document. A header parameter is a tool argument over MCP; a cookie is read
  from the agent's own request. Reading `Authorization` this way is refused,
  since `auth=` owns it.
- **Added: `File` and `StreamingResponse`.** A handler returns `File(path,
  filename=...)` to send a file it chose after its own checks, such as a
  download behind `auth=`: the server streams it from disk with `ETag`,
  `Last-Modified`, `304`, ranges and `HEAD`, as it does a static file, and
  `Content-Disposition` carries any filename. A `StreamingResponse(source)`
  sends an async iterable's chunks as they come, waits for a slow client
  instead of buffering, and closes the source when the client leaves; if the
  source raises, the connection is closed without ending the body, so a client
  sees a failed download rather than a short one. Both were previously
  possible only by reading the whole body into memory.
- **Added: `Stream(...)` names a streamed body's media types.** `body:
  BodyStream = Stream("multipart/form-data")` documents the request body as a
  form, so the documentation page sends one to a route that reads
  `body.parts()`, and answers `415` to any other content type before the
  handler runs. A `BodyStream` without it is still documented as
  `application/octet-stream`.
- **Added: `status=` and `responses=` on routes.** `@app.post("/notes",
  status=201)` sends a plain return value with that status and documents it as
  the success response; `responses={404: "No such note"}` documents the errors
  a route raises. A handler annotated `-> None` is documented as `204`, and
  `429` with `Retry-After` appears wherever a rate limit applies. `oxbrook
  new` and the guides use `status=` where they returned `Reply(...,
  status=201)`.
- **Added: `Literal` and `Enum` path and query parameters.** The allowed
  values are checked in Rust, a value outside them is a `422`, an `Enum`
  parameter receives the member, and the values appear in OpenAPI and tool
  schemas as an `enum`.
- **Added: constraints on path and query parameters.** `ge`, `gt`, `le`, `lt`,
  `min_length`, `max_length` and `pattern` in `Annotated[...]`, from
  `Field(...)` or `annotated_types`, are checked in Rust (a `422` with
  pydantic's error type and message), shown in OpenAPI and tool schemas, and
  applied to tool calls. They used to be accepted and ignored.
- **Added: a `verify` function can take the request.** `APIKey`, `Bearer` and
  `Basic` pass the request by keyword to a `verify` that declares a `request`
  parameter, so a credential can be looked up through the worker loop's pool
  in `request.state`. Without it, a lookup had nowhere loop-safe to find a
  database connection.
- **Changed: `request.cookies` keeps the first value of a repeated name**,
  where it kept the last. A browser sends the cookie with the most specific
  path first, and a `Cookie()` parameter reads the same one.
- **Changed: an SSE stream whose source raises is cut, not ended.** The error
  is logged as before, and the connection is now closed without finishing the
  body (an HTTP/2 stream is reset), so a proxy or a reader can tell a failed
  stream from one that finished. `EventSource` reconnects as it did.
- **Changed: `oxbrook new` writes a `create_app()` factory.** Settings reach
  handlers as `request.state.settings` instead of a module-level instance
  imported by name, which no test could replace. A test builds its own app
  with `create_app(AppSettings(...))`; the configuration guide shows the
  pattern.
- **Changed: `oxbrook routes` shows rate limits and the probes.** Each route's
  own limit is in its notes, an app-wide one is stated under the table, and
  `/livez`, `/readyz` and `/metrics` are listed, since they are served on the
  same port without a route. In `--json`, a note can now contain a comma; in
  the table, notes are separated by `; `.
- **Fixed: a tool call's path and query arguments were not checked.** An
  agent's `"abc"` reached a handler parameter declared `int`, and an
  impossible date reached one declared `date`. Arguments now pass the same
  coercion as a URL's values, in Rust, and a bad one is a tool error before
  the handler runs.
- **Fixed: an application's own logs were dropped under `oxbrook run`.**
  `--log-level` set only Oxbrook's loggers, so an app's INFO lines never
  printed and its DEBUG lines could not be turned on. It now sets the root
  logger too, when the command is the one configuring logging.
- **Fixed: durable topics warned with redis-py 8.2.** The Redis client behind
  durable topics was given redis-py's synchronous retry policy, which redis-py
  8.2 replaces on first use with a `UserWarning`. It now gets the asyncio one.
- **Docs: repository files are linked.** Pages that named an example or a test
  by its path in the repository now link it on GitHub at the release's tag,
  and the steps that needed a clone of the repository (`make up`) say so or
  give a command that works without one.

## 0.4.1 — 2026-12-06

- **Fixed (security): an agent session could be used by another caller.** On
  the handshake wire, anyone holding a session's id could open its stream and
  receive the notifications of the topics its owner followed, and could end
  the session. Each request was still authenticated on its own, so no tool or
  resource the second caller was refused became callable. A session now
  belongs to the principal that opened it, and a request under any other
  principal is answered `404`, as for an unknown session. A client that
  changes identity mid-session starts a new one.
- **Fixed: stopping a server while an agent followed a topic** destroyed the
  task feeding it mid-wait, with a "Task was destroyed but it is pending"
  report. Each worker loop now ends those tasks before it closes.

## 0.4.0 — 2026-12-06

- **Breaking: `Tickets.issue()` is a coroutine.** Write
  `await tickets.issue(who)`; a ticket kept in Redis is written before it is
  handed out.
- **Breaking: topics reach agents only with `resource=True`.**
  `app.topic(name, resource=True)` lists the topic over MCP and lets agents
  read and follow it, under the topic's own `auth=`, which defaults to the
  app's. Before, every topic was readable by any agent that reached `/mcp`,
  so `App(auth=..., mcp_auth=None)` exposed topics only protected routes
  published to. `resources/list` now shows a caller only the topics it may
  read. An MCP request that fails inside the server answers
  `internal error` instead of the exception's text.
- **Breaking: worker loops start at once.** Every loop's `worker_lifespan`
  runs at the same time instead of one after another, so eight loops each
  opening a pool in 250 ms start in about 0.27 s instead of 2 s. On the
  free-threaded build the hook therefore runs on several threads at once;
  shared state it touches needs a lock. A failed startup still tears down every loop that started.
- **Idle WebSockets use a quarter of the memory.** An open socket held a
  128 KiB read buffer from its first message on; it now holds 16 KiB, at the
  same echo throughput. An idle WebSocket costs the server about 43 KiB
  rather than 156, and a plain connection about 5 KiB less than before.
- **WebSockets over HTTP/2.** The server offers RFC 8441's extended
  `CONNECT`, so a browser on an HTTP/2 connection opens a socket as another
  stream instead of a separate HTTP/1.1 connection. Handlers see the same
  handshake on either protocol.
- **Rate limits across instances.** `RateLimit(..., redis_url=..., name=...)`
  keeps the budget in Redis, so every process behind a load balancer spends
  from one budget instead of each allowing the full limit. The in-memory check
  still runs first. If Redis cannot be reached, requests are let through and
  the failure logged.
- **Wheels for Windows on ARM.** `win_arm64` wheels on both interpreter
  builds, built and tested on an ARM runner.
- **Fixed: bursts of durable-topic publishes failed.** More than a hundred
  Redis commands in flight on one worker loop raised instead of waiting for a
  connection, so most of a burst of `emit()`s to a durable topic failed. They
  now wait for a free connection.
- **Multipart uploads can be streamed.** `body.parts()` on a `BodyStream`
  reads `multipart/form-data` a part at a time as it arrives, so a large file
  goes to disk without the body or the file being held in memory. It uses the
  same parser as `request.form()` and answers with the same statuses.
- **Wheels for Alpine Linux.** musllinux 1.2 wheels for x86-64 and ARM, on
  both interpreter builds, so `pip install oxbrook` on Alpine no longer needs
  a Rust toolchain.
- **Followed topics deliver their messages on the 2026-07-28 MCP wire.** Each
  `notifications/resources/updated` from `subscriptions/listen` carries the
  message under `_meta["oxbrook/message"]`. An in-memory topic delivered the
  notification alone before, with nothing to read behind it.
- **WebSocket tickets across processes.** `Tickets(redis_url=...)` keeps
  tickets in Redis, so a socket can reach any process behind a load balancer
  and a ticket still opens only one. The principal's subject, scheme, scopes,
  roles and claims travel with it; `user` does not, and `issue()` refuses a
  principal that has one.
- **Worker-count detection on Windows** counts physical cores, and the
  performance cores of a hybrid processor, as it already did on macOS and
  Linux. It counted logical processors before, so hyper-threading doubled
  the default number of loops.
- **Sockets can re-check their credentials.** `app.websocket(...,
  recheck=60)` runs the route's `auth=` again every minute against the
  credentials the socket was opened with, and closes it with `4001` or `4003`
  once they are refused: an expired token, a session past its age, a revoked
  key. A provider outage closes nothing.
- **`ws.close(code, reason)`** sends a close status and reason.
- **Form routes can be agent tools.** A `tool=True` route that binds a form
  with `Form()` takes the form's fields as tool arguments and receives them as
  a URL-encoded body, so its middleware and validation run as over HTTP.
  Forms with files and streaming routes are still refused.
- **Multi-tenant Entra APIs.** `OIDC.entra("organizations", audience=...,
  tenants=[...])` accepts access tokens from the listed tenants, or from any
  with `tenants="any"`; `"common"` takes personal accounts too. Each token
  must come from the issuer of the tenant it names.
- **Fixed: a reply that could not be encoded was sent after its transaction
  committed.** A handler whose return value was not JSON-encodable answered
  `500` while the write it made through a dependency was kept. On a route
  whose dependencies have teardown, the result is now encoded first, so the
  failure reaches the dependency and the transaction rolls back.
- **Renewed TLS certificates are picked up without a restart.** The server
  looks at `tls_cert` and `tls_key` once a minute and serves a changed pair
  to new connections. A pair that does not load, such as a certificate whose
  new key has not been written yet, leaves the current one in use.
- **Rate limits per user.** `RateLimit(..., key="principal")` counts by the
  caller `auth=` found, so one user is one budget across all their keys,
  tokens and sessions and from any address. A request with no caller,
  including one whose credential was refused, counts by its address. The
  check runs after authentication, on a worker loop, and its `429`s are
  counted in the metrics like the server's own.
- **HTTP/2 accepts 64 KiB of request headers**, up from 16 KiB. A request
  with 20 KiB of cookies was served over HTTP/1.1 and refused with `431` over
  HTTP/2. The limits on both protocols are now documented.
- **Precompressed static files.** `app.static(..., precompressed=True)` sends
  `app.js.br` or `app.js.gz`, where a build step wrote one beside `app.js`, to
  a client that accepts it. A variant older than its original is ignored, and
  range requests get the original.
- **An admin port for probes and metrics.** `run(admin_port=9000)`, or
  `--admin-port`, serves the health probes and `/metrics` on a port of their
  own, and only there. On the main port a probe waited for a connection slot
  like any request, so a server at `max_connections` could leave a liveness
  probe unanswered until it timed out and the instance was restarted.
- **Resumable subscriptions.** `topic.subscribe(since=...)` on a durable topic
  replays what came after a stream id, then follows live messages with none
  missed or repeated across the switch, yielding `Message` objects that carry
  their ids. An `SSE` response sends each id, so a feed that passes the
  browser's `Last-Event-ID` header as `since` picks up after a reconnect
  where it left off.
- **A durable topic's tail resumes where it was after an outage**, so
  messages other nodes published while this one was cut off from Redis
  arrive late instead of not at all.
- **Fixed: a durable topic's tail outlived the server.** Stopping a server
  left the task following Redis pending on a closed worker loop, where it was
  destroyed mid-read. Each worker now stops the tails it runs as it shuts
  down, and `Topic.close()` cancels a tail from the loop it runs on.
- **Logging out at the provider.** `OAuthLogin(provider_logout=True)` sends
  the person to the provider's `end_session_endpoint` on logout, so the next
  login asks for a password instead of going straight through.
- **WebSocket authorizers are cancelled** when the handshake times out or the
  client leaves, as handlers are. One that stalled used to keep running after
  the `504`.
- **Origin patterns.** CORS and WebSocket origins may hold one `*` in the
  first label of the host, such as `https://*.preview.example.com`, for
  preview deployments. It matches one label and nothing else.
- **Routers have tags and exception handlers.** `Router(tags=[...])` groups
  a router's operations in OpenAPI, and `@router.exception_handler(...)` maps
  exceptions for its routes, taking precedence over the app's.
- **`Router.static`.** A router can mount static files, carried through the
  prefixes it is included under. Refused on a router with an `auth=`
  declaration, since files are served before authentication.
- **Fixed: a static mount at a prefix served 404 for its own index.**
  `app.static("/docs", ...)` redirected `/docs` to `/docs/`, which then
  answered 404 instead of the directory's `index.html`. Mounts at `/` were
  not affected.
- **Invalid statuses and headers are refused with a reason.** A status
  outside 100–599, or a header name or value HTTP cannot carry, is a `500`
  whose log names the status or header, instead of an unexplained `500` or,
  for the status, a malformed status line.
- **Two concurrent `request.read()` calls** on one request both finish.
  The first used to wait forever.
- **New projects get CI.** `oxbrook new` writes a GitHub Actions workflow
  that runs the project's tests on free-threaded 3.14.
- **Firebase.** A tested pattern for Firestore and the Realtime Database
  through the Admin SDK: one app per process from `lifespan`, routes
  `blocking=True`, transactions in both databases. Tested against the
  emulators. On the free-threaded build, Firestore's grpcio turns the GIL back
  on; the Realtime Database does not. See the Firebase guide and
  `examples/firebase/`.
- **MongoDB.** A tested pattern on PyMongo's async client: a client per
  worker loop, a transaction per request, documents returned as they are or
  read into pydantic models. MongoDB's `ObjectId` encodes as its hex string
  and `Decimal128` as a string, wherever Oxbrook writes JSON. See the MongoDB
  guide and `examples/mongo/`.
- **Tracing.** `App(telemetry=Telemetry())` makes every request a handler
  answers an OpenTelemetry server span, named after its route, joined to the
  caller's trace through `traceparent`, and current while the handler runs so
  instrumented clients continue the trace. Spans start at the request's
  arrival and record the time it waited for a worker loop. MCP requests are
  spans of their own, after OpenTelemetry's MCP conventions. Needs only
  `opentelemetry-api` (`oxbrook[otel]`); an app without `telemetry=` never
  imports it and runs exactly as before.
- **Faster import.** `import oxbrook` no longer imports redis-py; durable
  topics import it when they first connect.
- **Response compression.** `App(compression=Compression())` compresses
  whole replies with brotli or gzip, as the client's `Accept-Encoding` asks,
  in Rust after the handler has answered. Streams, static files, images and
  bodies under `min_size` (1 KiB) are sent as they are; a reply opts out with
  `Cache-Control: no-transform`. Off unless set.
- **Health checks.** `App(health=Health())` serves `/livez` and `/readyz`.
  Liveness fails only when a worker loop has left requests waiting longer
  than `stall_after`, and is answered by the server even when every loop is
  stuck. Readiness runs `@health.check` functions on every worker loop
  against that loop's state, and fails while draining. `drain_delay` keeps
  serving, unready, for a few seconds after a stop, so a load balancer
  notices before the listener closes.
- **Metrics.** `App(metrics=Metrics())` serves the server's own metrics at
  `/metrics` in the Prometheus text format: requests and durations by route
  template and status, time waiting for a worker loop, queue depth per loop,
  connections, and requests shed or timed out. Measured in Rust and answered
  without a worker loop.
- **Rate limits.** `App(rate_limit=RateLimit("600/minute"))` limits every
  client across the app, and `rate_limit=` on a route or router adds a budget
  of its own; one `RateLimit` object is one budget. Counted by address (IPv6
  by /64) or by a header such as an API key, refilled continuously, and
  answered `429` with `Retry-After` in Rust before a worker loop sees the
  request. A route's limit applies to agents calling it as a tool too.
- **The client's address.** `request.client` is the caller's IP, and
  `App(trusted_proxies=...)` says which peers' `X-Forwarded-For` to believe:
  a list of networks, or how many proxies stand in front.
- **Configuration.** `oxbrook.Settings` is a pydantic model read from
  environment variables, with a prefix, secrets files, and every missing or
  invalid variable reported at once by name, never by value. Every
  `oxbrook run` option reads `OXBROOK_<OPTION>`, and `PORT` is followed;
  `--env-file` loads a `.env` for development and is re-read on reload.
  `oxbrook settings main:app` lists what an app needs and exits 1 if the
  environment does not provide it.
- **Work after the response.** `request.after_response(fn, *args, **kwargs)`
  runs `fn` on the handler's loop once the response is sent — awaited if
  async, on the blocking threadpool if not — in order, with failures logged.
  Nothing runs if the handler raised. The request keeps its place under
  `max_concurrency` until the work is done, so it is bounded and a graceful
  shutdown waits for it.
- **Documentation for coding assistants.** The site publishes `llms.txt`, an
  index of every page that opens with the rules where Oxbrook differs from
  FastAPI, and `llms-full.txt`, the whole documentation with the API reference
  in one file. Every page is also served as Markdown beside its HTML, and has
  a **Copy page** button. All of it is generated from the same sources as the
  site at build time.
- **`oxbrook new`.** Starts a project that passes its own tests from the
  start: an API in a router, settings, health probes, a pytest suite against
  the real server, and an `AGENTS.md` (imported by `CLAUDE.md`) that sends a
  coding assistant to the documentation and lists the rules where Oxbrook
  differs from FastAPI. The dependency is pinned to the installed minor
  version.
- **Fixed:** Ctrl-C stopped a server with several worker loops only after the
  whole `shutdown_grace`, and a Ctrl-C sent just as the server started was
  ignored. Both now stop at once.

## 0.3.0 — 2026-10-06

- **Authentication**, in `oxbrook.auth`. `auth=` on the app, a router, a route
  or a WebSocket declares who may call it, and the nearest declaration wins:
  `App(auth=...)` protects every route that does not say `auth=None`. Shipped
  schemes are `APIKey`, `Bearer`, `JWT`, `Basic` and `SessionAuth`; anything
  else is a class with one `async authenticate(request)` method. `a | b`
  accepts either, `.requires("scope")` adds a requirement, `optional(...)`
  lets anonymous callers through, and the handler gets the caller with
  `Depends(principal)`.
- The framework enforces the rules an app would otherwise get wrong by hand: a
  credential that is present and wrong is refused rather than falling through
  to the next scheme or to anonymous access; missing or wrong is `401` with a
  `WWW-Authenticate` challenge per scheme, known but not allowed is `403`; an
  API key reaches the app as its digest; a JWT's algorithm family, audience,
  issuer and expiry are always checked, and a refusal says "invalid" or
  "expired" and nothing finer; tokens in the query string are not looked for;
  Basic is refused over plain HTTP; no credential reaches a log line.
- **Authentication runs before the request body is read.** A refused upload is
  answered before it arrives, and the connection survives the refusal.
  Middleware outside the check finds the body unread: `request.body` raises
  there, and `await request.read()` reads it.
- One declaration covers every surface: a WebSocket's `auth=` is checked
  before the handshake, a tool call is checked against its route's
  declaration with the agent's headers, and the OpenAPI document lists
  `securitySchemes` and each operation's `security`.
- **OpenID Connect providers**: `OIDC(issuer, audience=...)` checks an identity
  provider's access tokens against the keys its discovery document names, with
  presets for Keycloak, Auth0, Entra ID, Okta, Cognito, Google and Firebase.
  Keys are fetched once per process and kept fresh; a rotated-in key is picked
  up by the first token that uses it, at most one fetch a minute; only the
  provider's public-key algorithms are accepted, each with its own kind of key;
  an unreachable provider is `503`, not `401`. `await scheme.load()` fetches the
  keys at startup.
- **Roles**, apart from scopes: `Principal.roles`, filled from a claim named by
  `roles_claim=` on `JWT` and `OIDC`, and checked by `.requires(roles=...)`. A
  role never satisfies a scope requirement, or the other way round. `claims=`
  on both requires claims to have given values.
- `JWT` and `OIDC` remember a verified token until it expires, so an RSA
  signature is checked once per token rather than once per request
  (`cache_size=`, `0` to turn it off).
- **Breaking: `SessionAuth` refuses cross-site requests.** A state-changing
  request authenticated by a session cookie must carry `Sec-Fetch-Site:
  same-origin`, an `Origin` naming the server or one of `trusted_origins`
  (the CORS origins by default), or, with neither header, an `X-CSRF-Token`
  equal to `SessionAuth.csrf_token(session)`; anything else is `403`. A script
  that posts with a session cookie and no `Origin` now needs the token.
  `csrf=False` turns it off.
- **WebSocket tickets**: `Tickets().issue(principal)` from an authenticated
  call, then `?ticket=...` on the socket URL. Single use, thirty seconds, read
  only from an upgrade: the one credential allowed in a URL.
- **Agents see only what they may call, and can log in by themselves.**
  `tools/list` leaves out tools whose declaration would refuse the caller.
  `App(mcp_auth=...)` gives `/mcp` a declaration of its own. With an `OIDC`
  provider, the app serves OAuth protected-resource metadata (RFC 9728) at
  `/.well-known/oauth-protected-resource/mcp`, and a `401` from `/mcp` points
  there, so an MCP client finds the provider, gets a token and retries.
- **Logging people in**: `OAuthLogin` runs the authorization-code flow with
  PKCE against an identity provider and leaves a session for `SessionAuth`.
  `routes(prefix="/auth")` gives `/auth/login`, `/auth/callback` and
  `/auth/logout`; `on_login(request, login)` receives a `Login` (the
  provider's subject, email, whether it was verified, the ID token's claims
  and the tokens) and returns what the session keeps. Presets for Google,
  Microsoft (any tenant, one tenant, work or personal accounts), GitHub and
  Keycloak, and `OAuthLogin(issuer, ...)` for any OpenID Connect provider.
  `state` and `nonce` are checked and single-use, the callback's `iss` is
  checked, `next` is followed only to a local path, the session is emptied
  before the login goes in, and logout is refused across sites. A failed
  login is `LoginFailed`.
- `TestClient.call_tool()` takes `headers=`.
- A response header can repeat: a list as a header's value sends it once per
  item.
- `Depends` works on WebSocket handlers. It raised `TypeError` on every
  connection.
- `TestClient.websocket()` takes `headers=`.

- **Every error is RFC 9457 problem details**, `application/problem+json`,
  whichever side answered it: an `HTTPError`, a validation failure, a missing
  route, a wrong method, a body over the limit, a server at capacity, a timeout,
  a handler that raised. A client parses one format for all of them. `HTTPError`
  takes `type=`, `title=`, `instance=` and `extensions=`; an exception handler
  can answer by raising one.
- **`request.locals`**, a dict for one request alone, where middleware leaves
  something for a handler or a dependency — the caller it authenticated, a
  request id. `request.state` is shared by every request on a worker loop, so
  it could never hold that. A tool call starts with a copy of the `/mcp`
  request's.

- **A dependency's teardown now sees how the request ended.** A generator
  dependency is finished the way a `with` block is: resumed after its `yield`
  if the handler returned, and with the handler's exception raised there if it
  did not. It used to be closed, which raises `GeneratorExit` at the `yield`
  every time — so `async with db.transaction(): yield db` rolled back on every
  successful request and nothing a handler wrote was kept, while the client was
  told it succeeded. And an exception raised during teardown, such as a commit
  that fails, was logged while the handler's `200` went out; it is now the
  request's outcome, and exception handlers apply to it.

- **One JSON encoding everywhere.** A handler's return, a `Reply`, an
  `HTTPError` detail, SSE, WebSockets, durable topics and MCP tool results all
  encode by pydantic's rules, which models already followed. A plain return of
  a `datetime`, `UUID`, `Decimal`, enum, database row or list of models was a
  `500` and now encodes; timestamps are ISO 8601, `Decimal` a string, NaN
  `null`.

- **A database guide**, with `examples/database/`: asyncpg with a pool per
  worker loop, a transaction per request, driver errors as responses,
  SQLAlchemy, and Alembic migrations that are safe for several replicas to run
  at once. Every part of it is run against PostgreSQL by the test suites, and
  `make verify` now requires PostgreSQL as it does Redis.

- **`app.per_worker(total)` and `app.workers`**, for sizing anything a
  `worker_lifespan` opens. That hook runs once per worker loop, so a pool
  written there is multiplied by a loop count the code never chose — and
  asyncpg's default pool, opened eagerly, is ten connections per loop, which is
  eighty on an eight-loop host against a PostgreSQL allowing a hundred.
  `per_worker` divides a process-wide budget across the loops, rounding down,
  and refuses a budget too small to share. The lifespan guide now shows this.

- **`blocking=True` on a route** runs a plain `def` handler on a threadpool
  instead of its worker loop. A handler that takes time without awaiting — a
  sync database driver, `requests`, `boto3`, Pillow — freezes every other
  request its loop is serving; measured, eight such handlers on four loops made
  an unrelated request wait 1829 ms, and 4 ms with the route declared blocking.
  The pool is one per process, bounded, sized with `app.run(blocking_threads=…)`,
  and starts no thread until a blocking handler runs. A blocking handler cannot
  be cancelled, so a client that leaves frees the loop but not the thread.
  A `def` handler on a route that does not declare it is still refused, and the
  error now names the fix.

- **The MCP endpoint speaks both of the protocol's transports.** A client that
  probes with `server/discover` gets the 2026-07-28 wire: self-contained
  requests, no handshake, no session, and `subscriptions/listen` answered with
  a stream. A client that does not falls back to the handshake wire, where
  `initialize` issues an `MCP-Session-Id`, a `GET` on `/mcp` opens a
  server-to-client stream and a `DELETE` ends the session. Both on the one
  endpoint; neither needs configuring.
- **An agent can follow a topic** rather than polling it, over either wire. The
  same declaration already serving browsers and WebSocket clients now feeds
  agents.
- `Origin` is validated on every request to `/mcp`, and a foreign origin is
  refused with `403` unless CORS already allows it.
- **Breaking:** the handshake wire now requires a session, so a client that
  posted `tools/call` to `/mcp` without calling `initialize` first receives
  `400`. `TestClient.mcp()` and `TestClient.call_tool()` handle this
  themselves and are unchanged; `TestClient.mcp()` also takes `headers=` now.
- **Breaking:** a value with no JSON form inside a `Reply`, an `HTTPError`
  detail or an MCP tool result is refused with a `500`, as a plain return
  always was, rather than sent as its `str()`. The same values inside a `Reply`
  also change form to match a plain return: a `datetime` is
  `"2026-09-23T10:00:00Z"` rather than `"2026-09-23 10:00:00+00:00"`, an enum
  is its value rather than `"Color.red"`, and NaN is `null` rather than the
  invalid bare `NaN`.
- **Breaking:** error bodies change shape. `{"detail": "..."}` is now
  `{"type": "about:blank", "title": "...", "status": ..., "detail": "..."}`
  with content type `application/problem+json`; a `422`'s list moves from
  `detail` to `errors`, and `RequestValidationError.errors` reads it from
  there. Errors that were `text/plain` — `404`, `405`, `413`, `426`, `500`,
  `503`, `504` — are problem details too. `HTTPError`'s `detail` must now be a
  string, with data in `extensions=`; with no `detail` given the body has
  none, where it used to repeat the status phrase. OpenAPI documents the
  `422` as `ValidationProblem`.
- **Breaking:** an exception raised in a dependency's teardown is now the
  request's outcome rather than a log line, and a dependency that yields twice
  is an error rather than a logged warning.
- Two handlers with the same name, such as `list_items` on two routers, no
  longer make the OpenAPI document invalid: each gets its method and path added
  to its `operationId`. A handler whose name is unique keeps it as before.

## 0.2.0 — 2026-09-21

- **Windows**, on both interpreter builds, with x86-64 wheels: `pip install`
  and run, with no WSL2 and no container. Ctrl-C, Ctrl-Break and the console
  closing all shut the server down gracefully, and `oxbrook run --reload`
  stops its server with Ctrl-Break so a reload still drains and still runs
  lifespan teardown. Windows is a development platform here: nothing on the
  site is measured there.
- A refusal decided before the request body is read — no such route, wrong
  method, a path parameter that will not coerce, a body over `max_body`, no
  capacity — now reads the body away briefly before answering. The client gets
  the answer rather than a connection reset, and the connection survives to
  carry the next request.
- Static mounts refuse names that Windows resolves to something other than a
  file under the mount: a drive-relative segment such as `C:passwd`, a device
  name such as `CON` or `NUL`, and names ending in a dot or a space. Refused
  on every platform, so a mount answers the same everywhere.

## 0.1.0 — 2026-09-16

The first release.

**REST**

- `App` with `get`, `post`, `put`, `patch`, `delete` and `route` decorators;
  handlers are `async def`.
- A radix-tree router per method. Path and query parameters typed by
  annotations — `str`, `int`, `float`, `bool`, `uuid.UUID`, `datetime.date`,
  `datetime.datetime`, `list[T]` — coerced in Rust, with `422` before a worker
  is woken.
- Pydantic request and response bodies; forms with `Form()`; multipart uploads
  with `UploadFile`; `BodyStream` for bodies larger than memory.
- `Router` with prefixes, nesting and its own middleware.
- Middleware, `HTTPError`, exception handlers, `Depends` with teardown.
- `lifespan` per process and `worker_lifespan` per worker loop.
- Signed cookie sessions, CORS, static files with ranges and conditional
  requests, OpenAPI 3.1 and a documentation page.

**Serving**

- HTTP/1.1 and HTTP/2; HTTPS with `tls_cert` and `tls_key`.
- Worker loops on free-threaded CPython 3.14, one loop on the standard build.
- `max_concurrency`, `max_connections`, `max_body`, `max_message`,
  `request_timeout` and `shutdown_grace`; graceful shutdown on `SIGINT` and
  `SIGTERM`.
- Handlers are cancelled when their client leaves before they answer, unless
  the route passes `cancel_on_disconnect=False`.
- The `oxbrook` command, also installed as `oxb`: `run` with `--reload`,
  `routes`, `openapi`.
- Logging through the standard `logging` module, with a JSON formatter and an
  access log.

**Streams**

- `Topic` with fan-out across worker loops and four backpressure policies.
- `SSE` responses and `@app.websocket` endpoints, with an authorizer that runs
  before the handshake and an origin check on by default.
- Durable topics over Redis with `App(redis_url=...)`: persisted messages,
  `history()`, shared across processes, and consumer groups.

**Agents**

- `tool=True` exposes a route over the Model Context Protocol at `/mcp`.

**Testing**

- `oxbrook.testing.TestClient`, which runs the real server, over HTTP or HTTPS.
