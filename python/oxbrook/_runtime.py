"""Code that runs *inside* the Python worker threads.

Rust calls `make_worker_loop` once per worker thread and registers a native
drain callback with `loop.add_reader`. When requests are queued, that callback
runs on this thread and schedules `run_handler` for each one, with path
parameters already coerced to Python objects.
"""

import asyncio
import datetime
import inspect
import logging
import sys
import uuid

from ._errors import PROBLEM, HTTPError, http_error_body, problem
from ._logging import logger
from ._middleware import Reply, merge
from ._response import File, Response, StreamingResponse, header_pairs
from ._schema import RequestValidationError, encode, is_model_instance, to_json
from ._sse import CLOSED, FULL, SSE, SSE_HEADERS, format_event
from ._websocket import WebSocket

after_log = logging.getLogger("oxbrook.after")


async def run_after(request) -> None:
    """Run what the handler added with `request.after_response`, in order.

    Awaited by the task that ran the handler, after its reply was handed over
    and before its slot is released: the work counts as in flight, so it is
    bounded by `max_concurrency` and a graceful shutdown waits for it.
    """
    for fn, args, kwargs in request._take_after():
        try:
            if _is_async(fn):
                await fn(*args, **kwargs)
            else:
                # Off the loop: a plain function that sends an email over SMTP
                # would otherwise freeze every request the loop is serving.
                app = request.app
                if app is not None:
                    await app._blocking.run(fn, *args, **kwargs)
                else:
                    await asyncio.to_thread(fn, *args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - one failure must not stop the rest
            after_log.exception(
                "after-response work raised",
                exc_info=exc,
                extra={"method": request.method, "path": request.path,
                       "work": getattr(fn, "__qualname__", repr(fn))},
            )


def _note(responder, exc) -> None:
    """Tell a traced request's span about an exception the log is getting.

    Only the telemetry adapter's responder listens; on an untraced request
    this is a failed attribute lookup, and only on a path that is already
    logging a traceback.
    """
    note = getattr(responder, "note_exception", None)
    if note is not None:
        note(exc)


def _is_async(fn) -> bool:
    """An `async def`, a partial of one, or an object whose `__call__` is one."""
    return inspect.iscoroutinefunction(fn) or inspect.iscoroutinefunction(type(fn).__call__)


async def run_websocket(handler, request, responder, core, params):
    """Run one WebSocket handler.

    `responder` is never used to send a reply here; the 101 already went out
    from the accept path. It is held only so the worker's in-flight count is
    released when this task ends, exactly as it is for an ordinary request.
    """
    loop = asyncio.get_running_loop()
    socket = WebSocket(core)
    gone = loop.create_future()

    def _peer_left():
        if not gone.done():
            gone.set_result(None)

    core.on_close(loop, _peer_left)

    if params is None:
        task = asyncio.ensure_future(handler(request, socket))
    else:
        task = asyncio.ensure_future(handler(request, socket, **params))

    failed = closed = False
    try:
        # Racing the handler against the close is what lets the common pattern
        # work: a handler blocked on `async for item in topic.subscribe()` has
        # no reason to notice its peer left, and would otherwise hold that
        # subscription and its in-flight slot forever.
        done, _ = await asyncio.wait({task, gone}, return_when=asyncio.FIRST_COMPLETED)
        if task not in done:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        else:
            exc = task.exception()
            if exc is not None:
                failed = True
                logger.exception("websocket handler raised", exc_info=exc)
                _note(responder, exc)
        core.close()
        closed = True
        # A peer leaving is how a socket normally ends, not a failure.
        if not failed:
            await run_after(request)
    finally:
        if not closed:
            core.close()
        responder.finish()


#: How long to wait before retrying a chunk the connection had no room for.
#: Only ever slept when the buffer is already full, which is to say when the
#: client is slower than the source and the connection is degraded anyway.
FULL_RETRY = 0.005


async def _wait_for_room(responder, chunk, gone):
    """Retry a chunk the connection had no room for.

    Only awaited when the buffer is already full, so the common path costs
    nothing: the caller tries first and comes here only if that fails.
    """
    result = FULL
    while result == FULL and not gone.done():
        await asyncio.sleep(FULL_RETRY)
        result = responder.send_chunk(chunk)
    return result


async def pump_sse(sse, responder):
    """Stream one SSE response until the source ends or the client leaves.

    This holds its worker's in-flight slot for the life of the connection,
    which is correct: a live stream is a request still being served, and it
    should count against `max_concurrency` like any other.

    The disconnect future matters more than it looks. Without it, a stream
    waiting on a quiet topic would sit in `__anext__` indefinitely and never
    discover its client had gone, leaking the subscription and the slot until
    something happened to be published.
    """
    loop = asyncio.get_running_loop()
    gone = loop.create_future()

    def _client_left():
        if not gone.done():
            gone.set_result(None)

    responder.start_stream(sse.status, "text/event-stream; charset=utf-8", SSE_HEADERS)
    responder.notify_disconnect(_client_left)

    iterator = sse.source.__aiter__()
    pending = None
    # A failed source cuts the stream rather than ending it (I-172). Most
    # EventSource clients reconnect either way, but a proxy, a log and any
    # other reader can then tell a failure from a stream that finished.
    aborted = False
    try:
        while True:
            if pending is None:
                pending = asyncio.ensure_future(iterator.__anext__())

            done, _ = await asyncio.wait(
                {pending, gone}, timeout=sse.ping, return_when=asyncio.FIRST_COMPLETED
            )

            if gone in done:
                break

            if pending in done:
                try:
                    item = pending.result()
                except StopAsyncIteration:
                    pending = None
                    break
                except Exception as exc:  # noqa: BLE001
                    # A source that raises mid-stream ends it, and says so.
                    logger.exception("sse source raised", exc_info=exc)
                    _note(responder, exc)
                    pending = None
                    aborted = True
                    break
                pending = None
                try:
                    chunk = format_event(item)
                except Exception as exc:  # noqa: BLE001
                    # The status is long gone, so the only honest answer is to
                    # end the stream. Logged here because nothing above will:
                    # this runs after the handler returned, so the wrapper's
                    # own except clause has already been left behind.
                    logger.exception("sse source produced an unsendable event", exc_info=exc)
                    _note(responder, exc)
                    aborted = True
                    break
                # `send_chunk` never blocks, because it runs on a worker
                # loop shared with every other request. When the buffer is
                # full it says so and returns, and this pump used to ignore
                # that: 252 of 400 events vanished from a stream whose client
                # read slowly, with nothing in the stream or the log to say a
                # gap existed. Waiting instead is what makes the documented
                # backpressure apply — the subscription behind this fills and
                # the topic's own policy decides what to drop, which is the
                # decision that belongs to whoever created the topic.
                result = responder.send_chunk(chunk)
                if result == FULL:
                    result = await _wait_for_room(responder, chunk, gone)
                if result == CLOSED:
                    break
            elif sse.ping is not None:
                # Idle. A comment line keeps proxies from closing the stream,
                # and doubles as a liveness check. A full buffer means the
                # connection is anything but idle, so a dropped ping costs
                # nothing and waiting for room would be pointless.
                if responder.send_chunk(b": ping\n\n") == CLOSED:
                    break
    finally:
        if pending is not None:
            pending.cancel()
        if aborted:
            responder.abort_stream()
        else:
            responder.end_stream()
        # Releases the topic subscription, if that is what was being iterated.
        close = getattr(sse.source, "close", None)
        if close is not None:
            close()


def send_file(request, responder, file, status, extra) -> None:
    """Hand a `File` to Rust, which reads and sends it off the worker loop.

    The conditional and range headers are read here, from the request Python
    already holds, rather than copied out of every request in Rust on the
    chance that its handler answers with a file.
    """
    if status is not None:
        # 200, 206, 304 or 416 is the file's answer to the request; a status
        # chosen in advance would contradict it.
        raise TypeError("a File decides its own status; a Reply around it cannot set one")
    headers = request.headers
    responder.send_file(
        file.path,
        file.content_type,
        file.header_list(dict(extra) if extra else None),
        headers.get("if-none-match"),
        headers.get("if-modified-since"),
        headers.get("range"),
        headers.get("if-range"),
    )


async def pump_stream(response, responder, status, extra) -> None:
    """Send a `StreamingResponse` as its source yields, until it ends or the
    client leaves. The same shape as `pump_sse`, without events or pings."""
    loop = asyncio.get_running_loop()
    gone = loop.create_future()

    def _client_left():
        if not gone.done():
            gone.set_result(None)

    headers = header_pairs({**response.headers, **dict(extra or ())})
    responder.start_stream(status or response.status, response.content_type, headers)
    responder.notify_disconnect(_client_left)

    iterator = response.source.__aiter__()
    pending = None
    # Set when the body is cut short. The status is out, so the only honest
    # signal left is to close the connection without ending the body, which
    # every client reports as an error rather than a shorter file (I-172).
    aborted = False
    try:
        while True:
            pending = asyncio.ensure_future(iterator.__anext__())
            await asyncio.wait({pending, gone}, return_when=asyncio.FIRST_COMPLETED)
            if not pending.done():
                break  # the client left; `finally` cancels the wait
            done, pending = pending, None
            try:
                chunk = done.result()
            except StopAsyncIteration:
                break
            except Exception as exc:  # noqa: BLE001
                # The status has gone out, so the body is cut short here and
                # the reason goes to the log, which nothing above will write:
                # the handler returned before this began.
                logger.exception("streaming response source raised", exc_info=exc)
                _note(responder, exc)
                aborted = True
                break
            if isinstance(chunk, str):
                chunk = chunk.encode()
            elif not isinstance(chunk, (bytes, bytearray, memoryview)):
                logger.error(
                    "streaming response source yielded %s, not bytes or str",
                    type(chunk).__name__,
                )
                aborted = True
                break
            result = responder.send_chunk(chunk)
            if result == FULL:
                # Waiting is the backpressure: the source is not asked for
                # its next chunk until this one has room.
                result = await _wait_for_room(responder, chunk, gone)
            if result == CLOSED:
                break
    finally:
        if pending is not None:
            pending.cancel()
            # Settled before closing: an async generator still inside the
            # cancelled step refuses `aclose` as already running.
            await asyncio.wait({pending})
        if aborted:
            responder.abort_stream()
        else:
            responder.end_stream()
        # An async generator's `finally` blocks run now, not when it is
        # collected: a cursor or a file it holds is released with the stream.
        close = getattr(response.source, "aclose", None)
        if close is not None:
            try:
                await close()
            except Exception as exc:  # noqa: BLE001
                logger.exception("streaming response source failed to close", exc_info=exc)


#: Constructors the Rust side calls for parameter types it validated but
#: cannot build. Values reaching these have already been canonicalised in Rust,
#: so they cannot fail here.
make_uuid = uuid.UUID
make_date = datetime.date.fromisoformat
make_datetime = datetime.datetime.fromisoformat


def make_worker_loop():
    """Build the asyncio loop for one worker thread.

    On Windows the loop has to be a selector loop. Rust registers the drain
    callback with `loop.add_reader`, and the proactor loop that Python uses by
    default there has no `add_reader` at all. Its `select()` watches sockets
    rather than file descriptors, which is why the wake pair is a loopback
    socket pair, and it watches at most 512 of them per loop — a ceiling on
    what handlers on one worker may hold open, not on the server's own
    connections, which are held by Rust.
    """
    if sys.platform == "win32":
        loop = asyncio.SelectorEventLoop()
    else:
        loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    return loop


async def run_handler(handler, request, responder, params, debug):
    """Await one handler and turn whatever it returns into a response.

    `params` is None for routes with no path parameters, which keeps the
    common case free of an extra dict and an unpacking call.

    `debug` is passed per server rather than held as module state, so two apps
    in one process cannot end up sharing one another's setting.
    """
    try:
        answered = await _respond(handler, request, responder, params, debug)
    except BaseException:
        # Cancelled, most likely: the client left before the answer. Nothing
        # set aside runs, and the slot is freed on the way out.
        responder.finish()
        raise
    # Frees the worker's concurrency slot now rather than whenever Python
    # happens to collect the responder — unless the handler left work for
    # after the response, which holds it until that work is done.
    if responder.finish_or_keep():
        try:
            if answered:
                await run_after(request)
        finally:
            responder.finish()


async def _respond(handler, request, responder, params, debug) -> bool:
    """Answer the request; True when the handler returned rather than raised,
    which is when the work it added for after the response should run."""
    try:
        result = await (handler(request) if params is None else handler(request, **params))
    except RequestValidationError as exc:
        responder.send(422, PROBLEM, exc.body)
        return False
    except HTTPError as exc:
        # The default handling, for a route with no middleware and no
        # registered handlers, which is wrapped in nothing. Anything registered
        # was already applied by the time an exception reaches here.
        try:
            responder.send(exc.status, PROBLEM, http_error_body(exc), header_pairs(exc.headers))
        except ValueError as refused:
            # A header the HTTPError carried that HTTP cannot: the same 500 a
            # bad header on any other reply gets, logged with its name.
            _unsendable(request, responder, refused, debug)
        return False
    except Exception as exc:  # noqa: BLE001 - a handler crash must still answer
        # The detail goes to the server's log. The client gets a status and
        # nothing else, unless the app was started with debug=True.
        logger.exception(
            "handler raised",
            exc_info=exc,
            extra={"method": request.method, "path": request.path},
        )
        _note(responder, exc)
        detail = f"{type(exc).__name__}: {exc}" if debug else None
        responder.send(500, PROBLEM, problem(500, detail))
        return False

    # Everything below is the response, and it can fail on its own: a value
    # pydantic or serde cannot encode, a `Response` whose body is not bytes, a
    # header the http crate refuses. Before this guard those escaped into the
    # asyncio task, the responder was dropped without a reply, and the client
    # got the connection-level fallback while the traceback went to asyncio's
    # default handler rather than the log.
    try:
        status_override = None
        extra_headers = None
        if isinstance(result, Reply):
            result, status_override, extra_headers = merge(result)

        if isinstance(result, SSE):
            await pump_sse(result, responder)
        elif isinstance(result, File):
            send_file(request, responder, result, status_override, extra_headers)
        elif isinstance(result, StreamingResponse):
            await pump_stream(result, responder, status_override, extra_headers)
        elif isinstance(result, Response):
            responder.send(
                result.status, result.content_type, result.encoded(), result.header_list()
            )
        elif result is None:
            responder.send(status_override or 204, "text/plain", b"", extra_headers)
        elif is_model_instance(result):
            # pydantic serializes straight to bytes, so this skips both a Python
            # str and our own JSON encoder.
            responder.send(
                status_override or 200, "application/json", to_json(result), extra_headers
            )
        elif isinstance(result, (bytes, bytearray, memoryview)):
            responder.send(
                status_override or 200,
                "application/octet-stream",
                bytes(result),
                extra_headers,
            )
        elif isinstance(result, str):
            responder.send(
                status_override or 200,
                "text/plain; charset=utf-8",
                result.encode(),
                extra_headers,
            )
        elif status_override is not None or extra_headers is not None:
            # send_json cannot carry a status or headers, so encode here instead.
            responder.send(
                status_override or 200, "application/json", encode(result), extra_headers
            )
        else:
            try:
                # Encoded in Rust, without building a Python str: the fast
                # path, for values that are already plain JSON.
                responder.send_json(200, result)
            except Exception:  # noqa: BLE001 - anything else takes the general encoder
                # A datetime, a UUID, a Decimal, a database row, a list of
                # models. The Rust encoder refuses these before sending
                # anything, so the responder is still unused here.
                responder.send(200, "application/json", encode(result))
    except Exception as exc:  # noqa: BLE001
        _unsendable(request, responder, exc, debug)
        return False
    return True


def _unsendable(request, responder, exc, debug) -> None:
    """Log why a response could not be sent and answer 500 instead.

    A status or header the server refuses names itself in `exc`: the check is
    made where Python can still see it, so the log says which header it was.
    """
    logger.exception(
        "response could not be sent",
        exc_info=exc,
        extra={"method": request.method, "path": request.path},
    )
    _note(responder, exc)
    detail = f"{type(exc).__name__}: {exc}" if debug else None
    try:
        responder.send(500, PROBLEM, problem(500, detail))
    except Exception:  # noqa: BLE001
        # Already answered, or a stream that had started. Nothing to add.
        pass
