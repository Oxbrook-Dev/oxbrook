"""Oxbrook: a fast Python web framework with a Rust core.

Async handlers, a radix-tree router with typed path and query parameters
coerced in Rust, pydantic request and response bodies, bounded concurrency,
and OpenAPI 3.1 generated from the same route metadata.
"""

from importlib.metadata import PackageNotFoundError as _NotInstalled
from importlib.metadata import version as _version

from ._app import App
from ._bodies import BodyStream, Part, Stream
from ._capabilities import Capability, CapabilityError
from ._compression import Compression
from ._core import Request
from ._cors import CORS
from ._depends import Depends
from ._errors import HTTPError
from ._forms import Form, FormData, UploadFile
from ._health import Health
from ._limits import RateLimit
from ._logging import JsonFormatter, json_logging
from ._metrics import Metrics
from ._middleware import Reply
from ._params import Cookie, Header
from ._redis import Consumer, Message, RedisBackend
from ._response import File, Response, StreamingResponse
from ._routers import Router
from ._schema import RequestValidationError
from ._security import Security
from ._sessions import Session, Sessions
from ._settings import Settings, SettingsError
from ._sse import SSE, Event
from ._streams import BLOCK, DROP_NEWEST, DROP_OLDEST, ERROR, Subscription, Topic, TopicFull
from ._telemetry import Telemetry
from ._websocket import WebSocket, WebSocketClosed

try:
    __version__ = _version("oxbrook")
except _NotInstalled:  # imported from a source tree that was never installed
    __version__ = "0+unknown"

__all__ = [
    "BLOCK",
    "CORS",
    "DROP_NEWEST",
    "DROP_OLDEST",
    "ERROR",
    "SSE",
    "App",
    "BodyStream",
    "Capability",
    "CapabilityError",
    "Compression",
    "Consumer",
    "Cookie",
    "Depends",
    "Event",
    "File",
    "Form",
    "FormData",
    "HTTPError",
    "Header",
    "Health",
    "JsonFormatter",
    "Message",
    "Metrics",
    "Part",
    "RateLimit",
    "RedisBackend",
    "Reply",
    "Request",
    "RequestValidationError",
    "Response",
    "Router",
    "Security",
    "Session",
    "Sessions",
    "Settings",
    "SettingsError",
    "Stream",
    "StreamingResponse",
    "Subscription",
    "Telemetry",
    "Topic",
    "TopicFull",
    "UploadFile",
    "WebSocket",
    "WebSocketClosed",
    "json_logging",
]
