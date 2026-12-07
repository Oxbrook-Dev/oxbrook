"""Explicit responses, for when returning a value is not enough.

Returning a dict or a model covers most handlers. This covers the rest: a
chosen status code, a content type that is not JSON, or bytes that are already
encoded and should not be touched.
"""

import os
from dataclasses import dataclass, field
from typing import Any


def header_pairs(headers: dict[str, Any]) -> list[tuple[str, str]] | None:
    """Headers as the (name, value) pairs sent, None for none.

    A value that is a list or tuple sends the header once per item. That is
    how two `WWW-Authenticate` challenges go out: one header each, which every
    client parses, rather than one header holding both, which many do not.
    """
    if not headers:
        return None
    pairs: list[tuple[str, str]] = []
    for name, value in headers.items():
        if isinstance(value, (list, tuple)):
            pairs.extend((name, item) for item in value)
        else:
            pairs.append((name, value))
    return pairs


@dataclass(frozen=True, slots=True)
class Response:
    """A ready-to-send response.

    `body` may be bytes or str; str is encoded as UTF-8. `headers` are sent in
    addition to the content type; a list as a value sends that header once
    per item.
    """

    body: bytes | str = b""
    status: int = 200
    content_type: str = "application/json"
    headers: dict[str, Any] = field(default_factory=dict)

    def encoded(self) -> bytes:
        """The body as bytes: a `str` body is encoded as UTF-8."""
        return self.body.encode() if isinstance(self.body, str) else bytes(self.body)

    def header_list(self) -> list[tuple[str, str]] | None:
        """The headers as (name, value) pairs, a list value becoming one pair per
        item; None when there are none."""
        return header_pairs(self.headers)


def _disposition(kind: str, filename: str) -> str:
    """A `Content-Disposition` every client reads, RFC 6266.

    `filename*` carries the real name, percent-encoded UTF-8, for the clients
    that read it, which is all current browsers. `filename` is an ASCII
    stand-in for the rest: a non-ASCII character, a quote or a backslash
    becomes `_`, since a quoted string cannot be trusted to escape them.
    """
    from urllib.parse import quote

    fallback = "".join(
        c if " " <= c <= "~" and c not in '"\\' else "_" for c in filename
    )
    return f"{kind}; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename, safe='')}"


@dataclass(frozen=True, slots=True, init=False)
class File:
    """A file on disk, sent without reading it into memory.

        @app.get("/tickets/{ticket_id}/attachment", auth=staff)
        async def attachment(request, ticket_id: int):
            ticket = await load(request, ticket_id)        # your own checks
            return File(ticket.path, filename=ticket.original_name)

    For a path the handler chose after its own checks; `app.static` is for a
    directory anyone may read. The file is answered the way a static file is:
    streamed from disk, with an `ETag` and `Last-Modified`, `304 Not Modified`
    for a conditional request it satisfies, and `206 Partial Content` for a
    `Range`, so a large download can resume. A path that is not a readable
    regular file answers 404.

    `filename` sets `Content-Disposition`, which makes a browser save the file
    under that name; `inline=True` asks it to display the file instead. The
    name may hold any characters: it is sent both percent-encoded and as an
    ASCII stand-in. `content_type` is guessed from the path's extension when
    not given. `headers` are added to the reply.

    The status is the file's to decide, so a `File` cannot be given one.
    """

    path: str
    filename: str | None
    content_type: str | None
    inline: bool
    headers: dict[str, Any]

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        filename: str | None = None,
        content_type: str | None = None,
        inline: bool = False,
        headers: dict[str, Any] | None = None,
    ) -> None:
        if not isinstance(path, (str, os.PathLike)):
            raise TypeError(f"File needs a path, got {type(path).__name__}")
        if filename is not None:
            if not isinstance(filename, str) or not filename:
                raise TypeError("filename must be a non-empty str")
            if any(c < " " or c == "\x7f" for c in filename):
                raise ValueError("filename holds a control character")
        object.__setattr__(self, "path", os.fspath(path))
        object.__setattr__(self, "filename", filename)
        object.__setattr__(self, "content_type", content_type)
        object.__setattr__(self, "inline", inline)
        object.__setattr__(self, "headers", dict(headers or {}))

    def header_list(self, extra: dict[str, Any] | None = None) -> list[tuple[str, str]] | None:
        """The headers sent with the file, `Content-Disposition` included."""
        headers = dict(self.headers)
        if self.filename is not None:
            kind = "inline" if self.inline else "attachment"
            headers.setdefault("Content-Disposition", _disposition(kind, self.filename))
        headers.update(extra or {})
        return header_pairs(headers)


@dataclass(frozen=True, slots=True)
class StreamingResponse:
    """A body sent as it is produced, from an async iterable of chunks.

        @app.get("/export.csv", auth=staff)
        async def export(request):
            async def rows():
                yield "id,subject\\n"
                async for ticket in request.state.db.cursor("select ..."):
                    yield f"{ticket.id},{ticket.subject}\\n"
            return StreamingResponse(rows(), content_type="text/csv")

    Each chunk is `bytes` or `str`, a `str` encoded as UTF-8. Headers go out
    with the first chunk and the rest follow as the iterable yields them; a
    client reading slowly makes the iteration wait, so memory holds a few
    chunks, never the body. When the client leaves, the iteration stops and
    an async generator is closed, so its `finally` blocks run.

    An iterable that raises cuts the response short. The status has gone out
    by then, so the error is logged and the connection is closed without
    ending the body (an HTTP/2 stream is reset). A client reports that as an
    error, never as a complete, shorter body; how much of what was produced
    before the failure reaches it depends on what the connection had flushed.
    The same happens if the iterable yields something other than `bytes` or
    `str`.

    Only an async iterable is accepted. A plain generator reading a file or a
    database would block the event loop every other request on it shares.
    """

    source: Any
    status: int = 200
    content_type: str = "application/octet-stream"
    headers: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not hasattr(self.source, "__aiter__"):
            raise TypeError(
                "StreamingResponse needs an async iterable, such as an async generator; "
                f"got {type(self.source).__name__}"
            )
