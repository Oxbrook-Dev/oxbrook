"""The app bench/guard.py runs under two Oxbrook versions at once.

One route per hot path the framework promises to keep fast. It must import
and behave the same on the release it is compared with, so it uses only API
that release has; a new feature gets a route here once it has shipped.
"""
import argparse
import tempfile
from pathlib import Path
from typing import Annotated

from oxbrook import App, Compression, Depends, Header, Request, Router
from oxbrook.auth import APIKey, Principal
from pydantic import BaseModel

KEY = "sk-guard-" + "k" * 40
DIGESTS = {APIKey.digest(KEY): Principal(subject="guard")}

app = App(compression=Compression())


@app.get("/")
async def hello(_: Request):
    return {"hello": "world"}


@app.get("/users/{user_id}")
async def user(_: Request, user_id: int):
    return {"user_id": user_id}


@app.get("/search")
async def search(_: Request, q: str, limit: int = 10):
    return {"q": q, "limit": limit}


class UserIn(BaseModel):
    name: str
    age: int
    email: str


class UserOut(BaseModel):
    id: int
    name: str
    age: int


@app.post("/users")
async def create_user(_: Request, body: UserIn):
    return UserOut(id=1, name=body.name, age=body.age)


@app.get("/headers")
async def headers(_: Request, x_request_id: Annotated[str, Header()]):
    return {"id": x_request_id}


async def page_size(request: Request) -> int:
    return 20


async def session():
    # A generator dependency: setup, then teardown after the handler.
    yield {"db": "conn"}


@app.get("/depends")
async def depends(_: Request, size: int = Depends(page_size), db=Depends(session)):
    return {"size": size, "db": db["db"]}


ITEMS = [{"id": i, "name": f"item {i}", "tags": ["a", "b", "c"], "price": i * 1.5}
         for i in range(100)]


@app.get("/items")
async def items(_: Request):
    # About 6 KB of JSON: over the compression threshold, so a client that
    # accepts gzip measures encoding plus compression.
    return ITEMS


# Auth and router middleware on their own router, so the routes above pay
# for neither.
private = Router(prefix="/private", auth=APIKey(header="x-api-key", verify=DIGESTS.get))


@private.middleware
async def stamp(request, call_next):
    reply = await call_next(request)
    reply.headers["x-guard"] = "1"
    return reply


@private.get("/me")
async def me(_: Request):
    return {"ok": True}


app.include(private)

_static = Path(tempfile.mkdtemp(prefix="oxbrook-guard-"))
(_static / "small.txt").write_bytes(b"x" * 2048)
app.static("/static", _static)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, required=True)
    p.add_argument("--workers", type=int, default=None)
    a = p.parse_args()
    app.run(host="127.0.0.1", port=a.port, workers=a.workers)
