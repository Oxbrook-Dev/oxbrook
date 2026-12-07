# Responses

Return whatever the handler has. Oxbrook decides how to send it.

| returned | sent as |
|---|---|
| `dict`, `list`, `int`, `float`, `bool` | JSON |
| a pydantic model | JSON, through pydantic's own serializer |
| `str` | `text/plain; charset=utf-8` |
| `bytes` | `application/octet-stream` |
| `None` | `204 No Content` |
| [`Response`](../reference/http.md#oxbrook.Response) | exactly what it says |
| [`SSE`](../streams/sse.md) | a `text/event-stream` that stays open |

## How values become JSON

One set of rules applies wherever Oxbrook writes JSON: a handler's return, a
`Reply`, an `HTTPError`'s detail, an SSE event, a WebSocket message, a durable
topic, and an MCP tool result. They are pydantic's, so a value encodes the same
inside a model as outside one.

| value | JSON |
|---|---|
| `datetime` | ISO 8601 string, `"2026-09-23T10:00:00.123000Z"`; a naive one has no offset |
| `date`, `time` | ISO 8601 string, `"2026-09-23"`, `"10:00:00"` |
| `timedelta` | ISO 8601 duration, `"PT1M30S"` |
| `UUID` | `"12345678-1234-5678-1234-567812345678"` |
| `Decimal` | string, `"12.50"`, so no precision is lost to a float |
| `Enum` | its value |
| `set`, `frozenset`, `tuple`, a generator | array |
| `bytes` inside a value | UTF-8 string |
| a dict with non-string keys | the keys as strings |
| NaN, infinity | `null`, since JSON has no way to write them |
| a pydantic model, at any depth | what the model serializes to |
| a mapping-like object, such as a database row | object, from its `keys()` |
| MongoDB's `ObjectId` | its 24-character hex string, `"6ad1f6af6efc1b1029c4b351"` |
| MongoDB's `Decimal128` | string, like `Decimal` |

Anything else is refused with a `500` and a logged `TypeError` naming the type,
rather than sent as its `repr`: a repr in a response reaches the client looking
like data, and can carry what it should not. Convert it first, or give it a
pydantic model.

Values that are already plain JSON are encoded in Rust without building a
Python string. Anything the table above had to convert takes pydantic's
encoder, which is also native code.

## Status and documented errors

A route that answers something other than `200` says so on its decorator:

```python
@app.post("/notes", status=201, responses={409: "A note with that title exists"})
async def create_note(_: Request, note: NoteIn) -> Note:
    if await exists(note.title):
        raise HTTPError(409, "A note with that title exists")
    return await save(note)
```

`status` is what a plain return value is sent with, and the success status in
the OpenAPI document. `responses` lists the other statuses the route can
answer, each documented as problem details with its description. A handler
annotated `-> None` is documented as `204`. `401`, `403`, `422` and `429`
appear on their own wherever `auth=`, parameters or a body, and a rate limit
make them possible.

A `Reply` or `Response` returned by the handler keeps its own status, for a
status decided at run time:

```python
return Reply(note, status=200 if existed else 201)
```

## Explicit responses

Return a `Response` when you need a specific status code, a content type that
is not JSON, or bytes that are already encoded and should not be touched.

```python
from oxbrook import Response

@app.get("/teapot")
async def teapot(_: Request):
    return Response(b"short and stout", status=418, content_type="text/plain")
```

Custom headers go alongside:

```python
Response(b"...", headers={"x-request-id": "abc"})
Response(b"...", headers={"www-authenticate": ["Bearer", 'Basic realm="api"']})
```

A list sends the header once per item, which is how a response carries two
challenges or two cookies.

`body` may be `bytes` or `str`; a `str` is encoded as UTF-8.

A status outside 100–599, or a header HTTP cannot carry, is refused before
anything is sent. That covers a name with a space, or a value with a newline,
which is how a value built from user input could otherwise add a header of its
own. The client gets a `500`, and the log names the status or the header but
not the header's value. This applies to every response, including the headers
of an `HTTPError` and a `Reply`.

## Files

Return a `File` to send a file from disk without reading it into memory: a
download behind `auth=`, an attachment found by a database lookup, an export
written to a temporary file.

```python
from oxbrook import File

@app.get("/tickets/{ticket_id}/attachment", auth=staff)
async def attachment(request: Request, ticket_id: int):
    ticket = await request.state.tickets.get(ticket_id)
    if ticket is None:
        raise HTTPError(404, "No such ticket")
    return File(ticket.attachment_path, filename=ticket.attachment_name)
```

The handler runs first, with its authentication and its own checks, and the
file is then read and sent by the server without a worker loop, as a
[static file](static.md) is:

- streamed from disk in chunks, so a large file costs a chunk of memory, not
  its size;
- with `ETag` and `Last-Modified`, answering `304 Not Modified` to a
  conditional request it satisfies;
- with `Accept-Ranges`, answering a `Range` with `206 Partial Content`, so a
  download can resume and a video can seek;
- `HEAD` answered with the length and no body.

A path that is not a readable regular file answers `404`. The path is used as
given, so build it from your own records, not from the client's input: a
`File` does not check that a path stays inside a directory, as `app.static`
does.

`filename` sets `Content-Disposition`, so a browser saves the file under that
name; `inline=True` asks it to show the file instead. Any characters are
allowed: the name is sent percent-encoded (`filename*`) and as an ASCII
stand-in (`filename`), for the clients that read only that. A control
character is refused. `content_type` is guessed from the path's extension when
not given, and `headers` are added to the reply.

The status of a file is the file's to decide: `200`, `206`, `304` or `416`.
A `Reply` around a `File` may add headers but not set a status, and a route's
`status=` does not apply to one.

## Streaming a body

Return a `StreamingResponse` to send a body as it is produced, from an async
iterable of `bytes` or `str` chunks:

```python
from oxbrook import StreamingResponse

@app.get("/tickets.csv", auth=staff)
async def export(request: Request):
    async def rows():
        yield "id,subject\n"
        async for ticket in request.state.tickets.all():
            yield f"{ticket.id},{ticket.subject}\n"
    return StreamingResponse(rows(), content_type="text/csv",
                             headers={"Content-Disposition": "attachment"})
```

The status and headers go out before the first chunk. After that:

- **A slow client slows the source.** The connection buffers a few chunks;
  when they are full the next chunk waits for room, so the source is not asked
  for more. Nothing is dropped and memory holds a few chunks, not the body.
- **A client that leaves stops it.** The iteration ends and an async
  generator is closed, so its `finally` blocks and `async with` exits run then:
  a cursor or a connection it holds is released with the stream.
- **A source that raises cuts the body short, visibly.** The status has
  already been sent, so the error goes to the log and the connection is
  closed without ending the body (on HTTP/2, the stream is reset). A client
  reports that as a failed download, never as a complete, shorter one. How
  much of what came before the failure reaches it depends on what the
  connection had already flushed, so a client must not rely on the partial
  body. A chunk that is neither `bytes` nor `str` is treated the same way.

The stream holds its worker's concurrency slot until it ends, like an
[SSE](../streams/sse.md) stream, because it is still being served. A `Reply`
around a `StreamingResponse` may set its status and add headers.

Only an async iterable is accepted. A plain generator that reads a file or a
database blocks the event loop that every other request on it shares; for a
file on disk, return a `File`.

Neither a `File` nor a `StreamingResponse` can be a tool's result: an agent
calling such a route over MCP receives a tool error saying so.

## Status codes you get for free

Each of these is [problem details](errors.md#the-error-shape),
`application/problem+json`, except `204`, which has no body.

- `204` when a handler returns `None`
- `404` when nothing matches the path
- `405`, with an `Allow` header, when the path exists for another method
- `413` when the body is over the limit
- `422` when a parameter or body fails validation
- `426` on a plain `GET` to a WebSocket route
- `500` when the handler raises, with no `detail`
- `503`, with `Retry-After`, when every worker is at its concurrency limit
- `504` when a handler does not respond within `request_timeout`
