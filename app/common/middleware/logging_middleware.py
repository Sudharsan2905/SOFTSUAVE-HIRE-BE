import time
import uuid

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import Response

from app.core.logging import logger

# Response-time budget: target <= 2s, hard ceiling 4s. Anything slower is logged loudly so it
# shows up in log search ("SLOW REQUEST") instead of hiding in the access log.
SLOW_WARN_MS = 2_000
SLOW_ERROR_MS = 4_000


class RequestLoggingMiddleware(BaseHTTPMiddleware):
    """Log every HTTP request with method, path, status code, and duration."""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        request_id = str(uuid.uuid4())[:8]
        start = time.perf_counter()

        response = await call_next(request)

        duration_ms = round((time.perf_counter() - start) * 1000, 1)
        route = getattr(request.scope.get("route"), "path", request.url.path)
        line = (
            f"{request.method} {request.url.path} → {response.status_code} "
            f"[{duration_ms}ms] req_id={request_id}"
        )
        if duration_ms >= SLOW_ERROR_MS:
            logger.error(f"SLOW REQUEST (>{SLOW_ERROR_MS}ms) route={route} {line}")
        elif duration_ms >= SLOW_WARN_MS:
            logger.warning(f"SLOW REQUEST (>{SLOW_WARN_MS}ms) route={route} {line}")
        else:
            logger.info(line)
        response.headers["X-Request-ID"] = request_id
        response.headers["Server-Timing"] = f"app;dur={duration_ms}"
        return response
