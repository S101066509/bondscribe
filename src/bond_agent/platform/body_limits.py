"""Bound total bytes before framework JSON parsing, including absent/false length."""

from uuid import UUID, uuid4

from fastapi.responses import JSONResponse


def body_limit(path):
    path = path.replace("/api/public/", "/api/", 1)
    if path == "/api/admin/automation/uploads":
        return 20 * 1024 * 1024
    return (
        4096
        if path == "/api/auth/login"
        else 65536
        if path in {"/api/query", "/api/chat/stream"}
        else 32768
    )


class BodyLimitMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        limit = body_limit(scope["path"])
        headers = scope.get("headers", [])
        lengths = [value for key, value in headers if key.lower() == b"content-length"]
        declared = None

        async def reject(status, code):
            try:
                request_id = str(
                    UUID(dict(headers).get(b"x-request-id", b"").decode("ascii"))
                )
            except (ValueError, UnicodeError):
                request_id = str(uuid4())
            response = JSONResponse(
                {
                    "code": code,
                    "message": "請求內容超過上限。"
                    if status == 413
                    else "請求長度格式不合法。",
                    "request_id": request_id,
                    "details": {"limit_bytes": limit},
                },
                status_code=status,
                headers={
                    "X-Request-ID": request_id,
                    "X-Content-Type-Options": "nosniff",
                    "Connection": "close",
                },
            )
            await response(scope, receive, send)

        if lengths:
            if (
                len(lengths) != 1
                or not lengths[0]
                or not all(48 <= x <= 57 for x in lengths[0])
                or len(lengths[0]) > 10
            ):
                return await reject(400, "INVALID_BODY_LENGTH")
            declared = int(lengths[0])
            if declared > limit:
                return await reject(413, "BODY_TOO_LARGE")
        chunks = []
        size = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            size += len(chunk)
            if size > limit:
                return await reject(413, "BODY_TOO_LARGE")
            chunks.append(chunk)
            if not message.get("more_body", False):
                break
        if declared is not None and declared != size:
            return await reject(400, "INVALID_BODY_LENGTH")
        pending = True

        async def bounded_receive():
            nonlocal pending
            if pending:
                pending = False
                return {
                    "type": "http.request",
                    "body": b"".join(chunks),
                    "more_body": False,
                }
            return await receive()

        await self.app(scope, bounded_receive, send)
