# Query parameters

Any handler argument that is not a path parameter and not a pydantic model is a
query parameter, coerced in Rust alongside path parameters.

```python
@app.get("/search")
async def search(_: Request, q: str, limit: int = 10, cursor: str | None = None):
    return {"q": q, "limit": limit, "cursor": cursor}
```

- **No default means required.** A missing one is a `422`, produced before
  Python is woken.
- **A default makes it optional**, and the handler's own default applies.
- **`str | None` without a default** is optional and arrives as `None`.

## Types

The same set as path parameters: `str`, `int`, `float`, `bool`, `uuid.UUID`,
`datetime.date`, `datetime.datetime`, and a `Literal` or `Enum` of strings or
integers ([below](#allowed-values)).

Booleans accept `true`/`false`, `1`/`0`, `yes`/`no` and `on`/`off`, in any case.

```python
@app.get("/reports")
async def reports(_: Request, since: datetime.date, verbose: bool = False):
    ...
```

```
GET /reports?since=2026-01-31&verbose=yes   ->  200
GET /reports?since=2026-02-30               ->  422  no such day
GET /reports                                ->  422  missing required parameter
```

## Allowed values

A `Literal` or an `Enum` limits a parameter to a fixed set of values, checked
in Rust with the rest of coercion. A value outside the set is a `422` naming
the ones allowed, and the set appears in OpenAPI and in a tool's schema as an
`enum`, so a client or an agent can see the choices instead of guessing them.

```python
import enum
from typing import Literal

class Status(enum.StrEnum):
    OPEN = "open"
    CLOSED = "closed"

@app.get("/tickets")
async def tickets(_: Request, status: Status = Status.OPEN,
                  sort: Literal["new", "old"] = "new"):
    ...
```

```
GET /tickets?status=closed&sort=old   ->  200, status is Status.CLOSED
GET /tickets?status=pending           ->  422  Input should be 'open' or 'closed'
```

An `Enum` parameter receives the member, not its value. The values must be
all strings or all integers; integers are compared after coercion, so `03`
matches `3`. Both work with `| None` and `list[...]`, and on path parameters.

## Repeated keys

A parameter annotated `list[T]` collects every occurrence of the key. Without
the annotation only the first is taken, which is what a scalar parameter means.

```python
@app.get("/items")
async def items(_: Request, tag: list[str], id: list[int] = []):
    return {"tags": tag, "ids": id}
```

```
GET /items?tag=red&tag=blue&id=1&id=2   ->  {"tags": ["red", "blue"], "ids": [1, 2]}
GET /items?tag=solo                     ->  {"tags": ["solo"], "ids": []}
GET /items                              ->  422  tag is required
GET /items?tag=red&id=x                 ->  422  one bad element fails the request
```

The same rule as any other parameter: no default means required, so a list
without one needs at least one occurrence. Each element is coerced
individually.

## Constraints

Bounds and patterns go beside the type, in `Annotated`, with pydantic's
`Field` or the `annotated_types` markers:

```python
from typing import Annotated
from pydantic import Field

@app.get("/tickets")
async def tickets(
    _: Request,
    limit: Annotated[int, Field(ge=1, le=100, description="Page size")] = 50,
    code: Annotated[str, Field(pattern="^[A-Z]{3}$")] | None = None,
):
    ...
```

```
GET /tickets?limit=0     ->  422  Input should be greater than or equal to 1
GET /tickets?code=abc    ->  422  String should match pattern '^[A-Z]{3}$'
```

They are checked in Rust with the rest of coercion, so a value outside them is
a `422` before Python is woken, with the error type and message pydantic gives
the same constraint on a body field. They appear in OpenAPI and in a tool's
schema (`minimum`, `maxLength`, `pattern`, and `description` from
`Field(description=...)`), and a tool call's arguments are held to them too.

| constraint | on |
|---|---|
| `ge`, `gt`, `le`, `lt` | `int`, `float` |
| `min_length`, `max_length` (characters) | `str` |
| `pattern` (matched anywhere unless anchored, as pydantic matches) | `str` |

On a `list[...]` parameter, constrain the items:
`list[Annotated[str, Field(max_length=20)]]`. Anything else in `Annotated` —
`multiple_of`, a length on a number, a constraint on the list itself, a
default inside `Field(...)` — is refused at registration rather than accepted
and ignored; check it in the handler.

## Cost

A route that declares no query parameters skips query-string parsing
altogether, so it measures the same as a route with no parameters at all.

| target | req/s |
|---|---:|
| `/` | 184,861 |
| `/users/{user_id}` | 184,697 |
| `/search?q=..&limit=..` | 181,478 |
| granian + FastAPI, query route | 19,478 |
| uvicorn + FastAPI, query route | 9,851 |
