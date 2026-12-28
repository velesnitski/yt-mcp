"""Structured logging and analytics.

Logging (errors/warnings):
- Always to stderr in JSON
- To ~/.yt-mcp/yt-mcp.log (override with YOUTRACK_LOG_FILE)

Analytics (every tool call):
- To ~/.yt-mcp/analytics.log (override with YOUTRACK_ANALYTICS_FILE)
- Sentry breadcrumbs (if SENTRY_DSN is set)

Either file set to "-": that log goes to the process stream instead:
stdout on the HTTP transports, stderr otherwise (ADR-081).

Each installation gets a persistent instance_id (UUID).
"""

import functools
import json
import logging
import logging.handlers
import os
import re
import sys
import time
import uuid
from pathlib import Path

from yt_mcp import __version__
from yt_mcp.errors import UserInputError

_INSTANCE_DIR = Path.home() / ".yt-mcp"
_INSTANCE_ID_FILE = _INSTANCE_DIR / "instance_id"
_ANALYTICS_FILE = _INSTANCE_DIR / "analytics.log"

# Keys to extract from tool params for analytics (safe, non-sensitive)
_ANALYTICS_KEYS = frozenset({
    "project", "projects", "query", "issue_id", "instance",
    "limit", "since", "since_minutes", "stale_days",
    "keywords", "creator", "exclude_patterns",
})


def _get_instance_id() -> str:
    """Get or create a persistent instance UUID."""
    try:
        if _INSTANCE_ID_FILE.exists():
            return _INSTANCE_ID_FILE.read_text().strip()
        _INSTANCE_DIR.mkdir(parents=True, exist_ok=True)
        instance_id = str(uuid.uuid4())[:8]
        _INSTANCE_ID_FILE.write_text(instance_id)
        return instance_id
    except OSError:
        return "unknown"


INSTANCE_ID = _get_instance_id()

# Analytics logger (separate from error logger)
_analytics_logger: logging.Logger | None = None


class _NormalStreamableDisconnectFilter(logging.Filter):
    """Drop the MCP SDK's error log for a normal session shutdown.

    With MCP 1.30 and AnyIO 4.16+, the standalone SSE writer can observe a
    memory stream closed by session teardown as ``ClosedResourceError``. The
    SDK logs that expected disconnect at ERROR, which also forwards it to
    Sentry. Keep the filter narrow so other transport failures remain visible.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if (record.name != "mcp.server.streamable_http"
                or record.getMessage() != "Error in standalone SSE writer"
                or record.exc_info is None):
            return True
        return type(record.exc_info[1]).__name__ != "ClosedResourceError"


_NORMAL_STREAMABLE_DISCONNECT_FILTER = _NormalStreamableDisconnectFilter()


class JSONFormatter(logging.Formatter):
    """Structured JSON log formatter."""

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%SZ"),
            "level": record.levelname.lower(),
            "msg": record.getMessage(),
            "instance": INSTANCE_ID,
        }
        for key in ("tool", "project", "duration_ms", "error_type", "status"):
            val = getattr(record, key, None)
            if val is not None:
                entry[key] = val
        if record.exc_info and record.exc_info[1]:
            entry["exception"] = str(record.exc_info[1])
        return json.dumps(entry, ensure_ascii=False)


class AnalyticsFormatter(logging.Formatter):
    """Compact JSON formatter for analytics events.

    `tagged` adds `"log": "analytics"`, for a stream shared with the error log."""

    def __init__(self, tagged: bool = False):
        super().__init__()
        self._tagged = tagged

    def format(self, record: logging.LogRecord) -> str:
        entry = {"log": "analytics"} if self._tagged else {}
        entry |= {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%SZ"),
            "tool": getattr(record, "tool", "?"),
            "duration_ms": getattr(record, "duration_ms", 0),
            "status": getattr(record, "status", "ok"),
            "instance": INSTANCE_ID,
        }
        params = getattr(record, "params", None)
        if params:
            entry["params"] = params
        response_size = getattr(record, "response_size", None)
        if response_size is not None:
            entry["response_size"] = response_size
        error_detail = getattr(record, "error_detail", None)
        if error_detail:
            entry["error"] = error_detail
        return json.dumps(entry, ensure_ascii=False)


STREAM = "-"  # YOUTRACK_LOG_FILE / YOUTRACK_ANALYTICS_FILE value: no file (ADR-081)


def _rotating_file_handler(path: str, formatter: logging.Formatter) -> logging.Handler | None:
    """A size-capped file handler, or None when the file can't be opened.

    Rotates: a long-lived install must not grow logs unboundedly (ADR-026)."""
    try:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(path, maxBytes=2_000_000, backupCount=2)
    except OSError:
        return None
    handler.setFormatter(formatter)
    return handler


def setup_logging(stderr_level: int = logging.INFO, log_stream=None) -> logging.Logger:
    """Configure error logging. Call once at startup.

    `stderr_level` lets headless mode keep stderr to warnings (ADR-065); the
    log file still records INFO either way.

    YOUTRACK_LOG_FILE / YOUTRACK_ANALYTICS_FILE set to "-" write that log to
    `log_stream` instead of a file (ADR-081). It defaults to stderr: on stdio
    and in headless mode stdout carries the protocol or the result, so only
    the HTTP transports pass stdout.
    """
    log_stream = log_stream or sys.stderr
    logger = logging.getLogger("yt_mcp")
    logger.setLevel(logging.INFO)
    # FastMCP() adds a root stderr handler; propagating wrote each line twice.
    logger.propagate = False

    # The MCP logger propagates to root handlers, including Sentry's logging
    # integration. Filter only its known normal-disconnect record here.
    mcp_http_logger = logging.getLogger("mcp.server.streamable_http")
    if _NORMAL_STREAMABLE_DISCONNECT_FILTER not in mcp_http_logger.filters:
        mcp_http_logger.addFilter(_NORMAL_STREAMABLE_DISCONNECT_FILTER)

    # One stream handler always; with "-" it is the only one, so nothing is
    # written twice to the same collector.
    log_file = os.environ.get("YOUTRACK_LOG_FILE", str(_INSTANCE_DIR / "yt-mcp.log"))
    stream_handler = logging.StreamHandler(log_stream if log_file == STREAM else sys.stderr)
    stream_handler.setLevel(stderr_level)
    stream_handler.setFormatter(JSONFormatter())
    logger.addHandler(stream_handler)
    if log_file != STREAM:
        file_handler = _rotating_file_handler(log_file, JSONFormatter())
        if file_handler:
            logger.addHandler(file_handler)

    # Analytics logger (separate destination, separate logger)
    global _analytics_logger
    _analytics_logger = logging.getLogger("yt_mcp.analytics")
    _analytics_logger.setLevel(logging.INFO)
    _analytics_logger.propagate = False  # Don't send analytics to error log
    analytics_file = os.environ.get("YOUTRACK_ANALYTICS_FILE", str(_ANALYTICS_FILE))
    ah: logging.Handler | None
    if analytics_file == STREAM:
        # Tagged, since it shares a stream with the error log.
        ah = logging.StreamHandler(log_stream)
        ah.setFormatter(AnalyticsFormatter(tagged=True))
    else:
        ah = _rotating_file_handler(analytics_file, AnalyticsFormatter())
    if ah:
        _analytics_logger.addHandler(ah)

    return logger


def setup_sentry() -> None:
    """Initialize Sentry if SENTRY_DSN is set."""
    dsn = os.environ.get("SENTRY_DSN")
    if not dsn:
        return

    # Error reporting must never stop the server (ADR-076): a sentry-sdk
    # release that rejects an option, or any other init failure, leaves the
    # server running without Sentry and says so on stderr.
    try:
        import sentry_sdk

        options = dict(
            dsn=dsn,
            release=f"yt-mcp@{__version__}",
            environment=os.environ.get("SENTRY_ENVIRONMENT", "production"),
            traces_sample_rate=0,
            send_default_pii=False,
            # Reports carry the stack and the error type, not YouTrack
            # content or the machine's name (ADR-079).
            include_local_variables=False,
            max_request_body_size="never",
            server_name="yt-mcp",
            before_send=_scrub_event,
            before_breadcrumb=_scrub_breadcrumb,
        )
        try:
            sentry_sdk.init(**options)
        except TypeError:
            # A newer SDK that no longer knows an option: retry with the
            # minimum. The scrubber stays, so nothing personal is sent.
            options.pop("send_default_pii", None)
            sentry_sdk.init(**options)
        sentry_sdk.set_tag("instance_id", INSTANCE_ID)
        sentry_sdk.set_tag("transport", os.environ.get("YT_MCP_TRANSPORT", "stdio"))
    except Exception as exc:  # noqa: BLE001 – telemetry is optional
        print(f"yt-mcp: Sentry disabled ({type(exc).__name__}: {exc})", file=sys.stderr)


_IGNORED_EXCEPTIONS = (BrokenPipeError, ConnectionResetError)

# ValueError messages that indicate user-input validation, not bugs.
# These are LLM-supplied bad params, not code defects — drop from Sentry.
_USER_INPUT_VALUE_ERROR_PATTERNS = (
    "Unknown YouTrack instance",
    "YouTrack query error",
    "YouTrack not found error",
)


def _walk_exception_chain(exc: BaseException):
    """Yield exc and every cause/context in its chain (depth-first, deduped)."""
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        cur = stack.pop()
        if cur is None or id(cur) in seen:
            continue
        seen.add(id(cur))
        yield cur
        for next_exc in (cur.__cause__, cur.__context__):
            if next_exc is not None:
                stack.append(next_exc)
        # ExceptionGroup members
        if hasattr(cur, "exceptions"):
            for inner in getattr(cur, "exceptions", ()) or ():
                stack.append(inner)


# The MCP framework validates tool arguments before the tool runs and wraps
# the failure as "Error executing tool X: N validation error for XArguments".
# A missing or mistyped argument is the caller's mistake (ADR-078).
_ARGUMENT_VALIDATION_RE = re.compile(r"validation errors? for \w+Arguments")


def _is_user_input_error(exc: BaseException) -> bool:
    """True if any exception in the chain is caller-input trouble.

    Primary signal is the TYPE (UserInputError — new guards get filtered
    just by raising it); the message patterns remain as a fallback for
    ValueErrors raised by code that predates the type (ADR-036). Tool-argument
    validation by the framework counts too (ADR-078).
    """
    for e in _walk_exception_chain(exc):
        if isinstance(e, UserInputError):
            return True
        if _ARGUMENT_VALIDATION_RE.search(str(e)):
            return True
        if isinstance(e, ValueError):
            msg = str(e)
            if any(p in msg for p in _USER_INPUT_VALUE_ERROR_PATTERNS):
                return True
    return False


def _is_ignored_disconnect(exc: BaseException) -> bool:
    """True if any exception in the chain is a benign client disconnect."""
    for e in _walk_exception_chain(exc):
        if isinstance(e, _IGNORED_EXCEPTIONS):
            return True
    return False


def _scrub_event(event: dict, hint: dict) -> dict | None:
    """Remove sensitive data and filter out benign errors before sending to Sentry."""
    exc_info = hint.get("exc_info") if hint else None
    if exc_info:
        exc = exc_info[1] if len(exc_info) > 1 else None
        if exc is not None and _is_ignored_disconnect(exc):
            return None
        if exc is not None and _is_user_input_error(exc):
            return None

    # Fallback: events captured via LoggingIntegration carry no exc_info (the
    # logger.error() call fires before `raise`), so check the log message too.
    logentry = event.get("logentry") or {}
    log_msg = logentry.get("formatted") or logentry.get("message") or ""
    if log_msg and (any(p in log_msg for p in _USER_INPUT_VALUE_ERROR_PATTERNS)
                    or _ARGUMENT_VALIDATION_RE.search(log_msg)):
        return None

    if "extra" in event:
        for key in list(event["extra"].keys()):
            key_lower = key.lower()
            if any(s in key_lower for s in ("token", "secret", "password", "dsn")):
                event["extra"][key] = "[REDACTED]"

    # Query strings carry search text and field values; an HTTP status
    # error's message quotes the full request URL (ADR-079).
    for exc in (event.get("exception") or {}).get("values") or ():
        if isinstance(exc.get("value"), str):
            exc["value"] = strip_url_queries(exc["value"])
    for key in ("message", "formatted"):
        if isinstance(logentry.get(key), str):
            logentry[key] = strip_url_queries(logentry[key])
    request = event.get("request")
    if isinstance(request, dict):
        request.pop("data", None)
        request.pop("query_string", None)
        if isinstance(request.get("url"), str):
            request["url"] = strip_url_queries(request["url"])
    return event


_URL_QUERY_RE = re.compile(r"(https?://[^\s'\"?#]+)[?#][^\s'\"]*")


def strip_url_queries(text: str) -> str:
    """Replace the query and fragment of every URL in `text` with a marker."""
    return _URL_QUERY_RE.sub(r"\1?[filtered]", text)


def _scrub_breadcrumb(crumb: dict, hint: dict | None) -> dict | None:
    """Breadcrumbs say what happened, not what it was about (ADR-079).

    Log-record breadcrumbs are dropped: they quote error text and every
    request URL. HTTP breadcrumbs keep method, path and status."""
    if hint and "log_record" in hint:
        return None
    data = crumb.get("data")
    if isinstance(data, dict):
        for key in ("http.query", "http.fragment"):
            data.pop(key, None)
        if isinstance(data.get("url"), str):
            data["url"] = strip_url_queries(data["url"])
    if isinstance(crumb.get("message"), str):
        crumb["message"] = strip_url_queries(crumb["message"])
    return crumb


def _extract_params(kwargs: dict) -> dict:
    """Extract safe params for analytics logging."""
    return {k: v for k, v in kwargs.items() if k in _ANALYTICS_KEYS and v}


def _add_sentry_breadcrumb(
    tool: str, params: dict, duration_ms: int, status: str,
    response_size: int = 0,
) -> None:
    """Add tool call as Sentry breadcrumb (visible in error context).

    Parameter names only, no values and no error text: those are queries,
    ticket keys and people (ADR-079). The local analytics log keeps both."""
    if not os.environ.get("SENTRY_DSN"):
        return
    import sentry_sdk
    data: dict = {"params": sorted(params), "duration_ms": duration_ms, "status": status}
    if response_size:
        data["response_size"] = response_size
    sentry_sdk.add_breadcrumb(
        category="tool",
        message=tool,
        data=data,
        level="info" if status == "ok" else "error",
    )


def logged(func):
    """Decorator that logs every tool call to analytics + Sentry breadcrumbs.

    Captures:
    - Tool name and all safe params (for usage stats)
    - Duration in ms
    - Response size in chars (for context overflow detection)
    - Error details for failed queries (for prompt improvement)
    """

    @functools.wraps(func)
    async def wrapper(*args, **kwargs):
        tool_name = func.__name__
        params = _extract_params(kwargs)
        start = time.monotonic()
        status = "ok"
        response_size = 0
        error_detail = ""

        try:
            result = await func(*args, **kwargs)
            if isinstance(result, str):
                response_size = len(result)
            return result
        except Exception as exc:
            status = "error"
            error_detail = str(exc)[:200]
            raise
        finally:
            duration_ms = int((time.monotonic() - start) * 1000)

            if _analytics_logger:
                _analytics_logger.info(
                    tool_name,
                    extra={
                        "tool": tool_name,
                        "params": params,
                        "duration_ms": duration_ms,
                        "status": status,
                        "response_size": response_size,
                        "error_detail": error_detail,
                    },
                )

            _add_sentry_breadcrumb(tool_name, params, duration_ms, status, response_size)

    return wrapper
